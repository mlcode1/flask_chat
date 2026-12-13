"""敏感凭证文件守卫的统一性测试。

背景（本次修复的缺口）：
  敏感文件名单原先只挂在 shell 通道（validate_shell_command 关 4c），
  于是出现「最危险的工具防得最严，看起来无害的只读工具反而是绕过口」：

    run_shell `cat .env`            → 已拦截（还会先弹确认框）
    read_code_file path=.../.env    → **明文读出**，且不弹确认框
    list_dir 仓库根                 → 列出 .env，等于替模型完成侦察

  更进一步，即使把 working_dir 挪进凭证目录，`cat credentials` 里的裸文件名
  既不含 `/` 也不以 `.` 开头，会被 _is_sensitive_token 的 looks_like_path
  短路放行，basename 也不含特征 → 照样读出 aws_secret_access_key。

  三个面同源：判定只看 basename、且名单只在一个通道生效。
  修复后名单收敛到 sandbox.is_sensitive_path 单一入口，按**路径每一段**判定，
  五个文件工具（read_code_file / list_dir / write_file / edit_file / run_shell）
  统一接入。

⚠️ 断言原则（项目既有教训）：
  - 不能只断言「返回了 error」——error 可能被上层宽泛 except 吞掉后仍假绿。
    这里一律断言**密钥字符串从未出现在返回值里**，这是物理上不可绕过的量。
  - 每个用例都有**前置断言**：先确认文件真的存在且含该密钥，
    否则「没泄露」可能只是因为文件压根没建出来。
"""
import json
import os

import pytest

from app.models import CodeRepository, db
from app.services import tool_service as ts
from app.services.sandbox import is_sensitive_path, validate_shell_command
from app.services.tool_service import execute_tool


# 三个互不相同的假密钥，分别对应三个绕过面。
# 用不同值是为了断言时能区分「哪条通道漏了」，而不是笼统地「有泄露」。
SECRET_ENV = "FAKE_SECRET_ENV_1111"
SECRET_AWS = "FAKE_SECRET_AWS_2222"
SECRET_KEY = "FAKE_SECRET_PEM_3333"

# 正常文件内容：用于验证守卫没有把合法读取一并误杀。
BENIGN_CONTENT = "print('hello world')\n"


@pytest.fixture(autouse=True)
def _reset_circuit_breaker():
    """每个用例前后清空熔断计数。

    ⚠️ 必须 autouse：_tool_failure_counts 是模块级 defaultdict，
    跨用例常驻。本文件大量制造「被拒绝」的返回，若不重置，
    连续 5 次后 read_code_file 会真的熔断 60 秒，
    后续用例拿到的是「因连续失败已被熔断」而不是守卫结果 ——
    断言「返回了 error」依然通过，于是假绿。
    """
    ts._tool_failure_counts.clear()
    ts._tool_last_failure_time.clear()
    yield
    ts._tool_failure_counts.clear()
    ts._tool_last_failure_time.clear()


@pytest.fixture
def repo(app, test_user, temp_dir):
    """把 temp_dir 登记成 test_user 的「已索引代码库」。

    _get_allowed_paths 只返回 status='indexed' 且属于该 user 的仓库路径，
    不建这条记录的话所有工具都会在路径校验阶段就被拒 —— 那测的是
    路径隔离而不是敏感文件守卫，用例就成了假绿。
    """
    with app.app_context():
        record = CodeRepository(
            name="guard_repo",
            path=temp_dir,
            status="indexed",
            user_id=test_user.id,
        )
        db.session.add(record)
        db.session.commit()

        yield temp_dir, test_user.id

        db.session.delete(record)
        db.session.commit()


def _write(root, rel_path, content):
    """在仓库内写文件（自动建父目录），返回绝对路径。"""
    full = os.path.join(root, rel_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)
    return full


def _assert_secret_absent(result, secret, channel):
    """核心断言：密钥字符串绝不能出现在工具返回值的任何位置。

    同时确认返回的是 error 而非 success —— 两个断言都要，
    因为「成功但内容被清空」同样算泄露通道失效。
    """
    assert secret not in result, (
        f"{channel} 仍泄露了密钥！返回值: {result[:400]}"
    )
    payload = json.loads(result)
    assert "error" in payload, (
        f"{channel} 应当返回 error 拒绝，实际: {payload}"
    )
    assert payload.get("status") != "success", f"{channel} 不应报告成功"


# ============================================================
# 1. 纯函数：单一判定入口的行为
# ============================================================


class TestIsSensitivePath:
    """is_sensitive_path 是两条通道共用的唯一名单入口。"""

    @pytest.mark.parametrize("path", [
        ".env",
        "./.env",
        "/repo/.env",
        "../proj/.env",
        ".env.production",
        "config/.env.local",
        "server.pem",
        "tls.key",
        "id_rsa",
        "id_ed25519",
        ".npmrc",
        ".git-credentials",
        ".pgpass",
        ".netrc",
    ])
    def test_credential_files_hit(self, path):
        assert is_sensitive_path(path) is True, f"{path} 应被判为敏感"

    def test_parent_segment_is_checked(self):
        """父目录段命中：basename 本身不含任何特征。

        这是本次修复的关键增强 —— 只看 basename 时该路径会被放行。
        """
        assert is_sensitive_path("repo/.aws/credentials") is True
        assert is_sensitive_path("repo/.kube/config") is True
        assert is_sensitive_path("/home/u/.ssh/authorized_keys") is True

    def test_credential_dirs_themselves_hit(self):
        """目录本身是凭证目录时也要命中（list_dir 依赖这一点整体拒绝）。"""
        assert is_sensitive_path("/repo/.aws") is True
        assert is_sensitive_path("/repo/.kube/") is True

    @pytest.mark.parametrize("path", [
        "app.py",
        "src/index.ts",
        "config/settings.py",
        "environment.ts",       # 含 "env" 但不含 ".env" 片段
        "dotenv.config.js",
        "shadow-dom/index.js",  # 含 shadow 子串，但 shadow 走精确名单
        "shadow/index.js",      # 目录名恰为 shadow，精确名单只查 basename
        "text-shadow.css",
        "box_shadow.py",
        "src/shadow/master.css",  # 段里有 shadow，但 basename 不是它
        "keys_handler.go",      # 含 key 子串，但不含 ".key"
        "keyvalue.js",
        "README.md",
        "package.json",
    ])
    def test_normal_source_files_not_flagged(self, path):
        """正常源码文件绝不能误伤 —— 否则代码库工具直接不可用。"""
        assert is_sensitive_path(path) is False, f"{path} 被误判为敏感"

    def test_empty_and_none_are_safe(self):
        assert is_sensitive_path("") is False
        assert is_sensitive_path(None) is False

    def test_windows_separator_normalized(self):
        """反斜杠路径也要能判（basename 提取不能只认 /）。"""
        assert is_sensitive_path("repo\\.aws\\credentials") is True
        assert is_sensitive_path("repo\\.env") is True


class TestShellTokenShortCircuitPreserved:
    """shell 通道的 looks_like_path 短路必须保留，否则误伤搜索模式。"""

    def test_bare_search_pattern_not_flagged(self):
        """`grep -r shadow .` 里的 shadow 是正则不是 /etc/shadow。"""
        from app.services.sandbox import _is_sensitive_token

        assert _is_sensitive_token("shadow") is False
        assert _is_sensitive_token("-r") is False
        assert _is_sensitive_token("env") is False

    def test_path_like_token_still_flagged(self):
        from app.services.sandbox import _is_sensitive_token

        assert _is_sensitive_token(".env") is True
        assert _is_sensitive_token("./.env") is True
        assert _is_sensitive_token("../x/.env") is True

    def test_grep_for_shadow_word_passes_validation(self):
        """端到端确认：搜索 shadow 关键字的命令不被误杀。"""
        ok, reason, _argv = validate_shell_command("grep -r shadow .")
        assert ok is True, f"搜索 shadow 被误拦: {reason}"

    def test_quoted_string_literal_mentioning_env_passes(self):
        """提交信息/文本参数里提到 .env 不应被误杀。

        shlex 已按空白切分，含空格的裸 token 必然来自引号字面量，
        它是文本不是文件名。不豁免的话 git commit -m 这类正常操作全挂。
        """
        ok, reason, _argv = validate_shell_command(
            'git commit -m "chore: ignore .env and secrets"'
        )
        assert ok is True, f"提交信息提到 .env 被误拦: {reason}"

        ok2, reason2, _argv2 = validate_shell_command('echo "add .env to gitignore"')
        assert ok2 is True, f"echo 文本提到 .env 被误拦: {reason2}"

    def test_bare_credential_filename_still_flagged_by_token(self):
        """反向：裸文件名（无空格）必须命中，豁免只给带空格的引号字面量。"""
        from app.services.sandbox import _is_sensitive_token

        assert _is_sensitive_token("id_rsa") is True
        assert _is_sensitive_token("server.pem") is True
        assert _is_sensitive_token(".env") is True
        # 带空格的引号字面量豁免
        assert _is_sensitive_token("chore: ignore .env") is False

    def test_grep_for_env_file_still_blocked(self):
        ok, reason, _argv = validate_shell_command("grep KEY .env")
        assert ok is False
        assert "敏感" in reason

    def test_cat_env_still_blocked(self):
        """回归：shell 通道原有防护不能因为重构而失效。"""
        ok, reason, _argv = validate_shell_command("cat .env")
        assert ok is False
        assert "敏感" in reason


# ============================================================
# 2. read_code_file —— 本次缺口的正面
# ============================================================


class TestReadCodeFileGuard:
    def test_dot_env_cannot_be_read(self, app, repo):
        root, uid = repo
        env_path = _write(root, ".env", f"OPENAI_API_KEY={SECRET_ENV}\n")

        # 前置断言：文件确实存在且含密钥，否则「没泄露」是假绿
        with open(env_path, encoding="utf-8") as f:
            assert SECRET_ENV in f.read(), "前置条件不成立：.env 里没有密钥"

        with app.app_context():
            result = execute_tool("read_code_file", {"path": env_path}, user_id=uid)

        _assert_secret_absent(result, SECRET_ENV, "read_code_file(.env)")

    def test_nested_credential_file_blocked(self, app, repo):
        """父目录段命中：.aws/credentials 的 basename 不含任何特征。"""
        root, uid = repo
        path = _write(root, ".aws/credentials", f"aws_secret={SECRET_AWS}\n")

        with open(path, encoding="utf-8") as f:
            assert SECRET_AWS in f.read(), "前置条件不成立"

        with app.app_context():
            result = execute_tool("read_code_file", {"path": path}, user_id=uid)

        _assert_secret_absent(result, SECRET_AWS, "read_code_file(.aws/credentials)")

    def test_private_key_blocked(self, app, repo):
        root, uid = repo
        path = _write(root, "deploy/server.pem", f"-----BEGIN-----{SECRET_KEY}")

        with open(path, encoding="utf-8") as f:
            assert SECRET_KEY in f.read(), "前置条件不成立"

        with app.app_context():
            result = execute_tool("read_code_file", {"path": path}, user_id=uid)

        _assert_secret_absent(result, SECRET_KEY, "read_code_file(server.pem)")

    def test_normal_file_still_readable(self, app, repo):
        """反向对照：守卫没有把合法读取一并堵死。"""
        root, uid = repo
        path = _write(root, "src/app.py", BENIGN_CONTENT)

        with app.app_context():
            result = execute_tool("read_code_file", {"path": path}, user_id=uid)

        payload = json.loads(result)
        assert payload.get("content") == BENIGN_CONTENT, (
            f"正常文件应能读出，实际: {result[:300]}"
        )

    def test_repo_name_alias_also_blocked(self, app, repo):
        """用仓库别名而非绝对路径也要拦住。

        守卫必须在 _validate_path（负责别名→绝对路径转换）**之后**执行，
        否则拿到的是原始入参、basename 判不出来。这条用例锁住该顺序。
        """
        root, uid = repo
        _write(root, ".env", f"TOKEN={SECRET_ENV}\n")

        with app.app_context():
            result = execute_tool(
                "read_code_file", {"path": "guard_repo/.env"}, user_id=uid
            )

        _assert_secret_absent(result, SECRET_ENV, "read_code_file(别名 .env)")


# ============================================================
# 3. list_dir —— 侦察面
# ============================================================


class TestListDirGuard:
    def test_sensitive_names_hidden_from_listing(self, app, repo):
        root, uid = repo
        _write(root, ".env", f"K={SECRET_ENV}")
        _write(root, "app.py", BENIGN_CONTENT)
        _write(root, "README.md", "# hi")

        with app.app_context():
            result = execute_tool("list_dir", {"path": root}, user_id=uid)

        # 清单本身也不能泄露密钥（它不回显内容，但文件名是侦察信息）
        assert SECRET_ENV not in result
        payload = json.loads(result)
        names = [i["name"] for i in payload["items"]]

        assert ".env" not in names, f".env 不应出现在清单里: {names}"
        assert "app.py" in names, "正常文件必须照常列出"
        assert "README.md" in names, "正常文件必须照常列出"
        assert payload.get("hidden_sensitive_files") == 1, (
            f"应报告隐藏了 1 个敏感文件，实际: {payload}"
        )

    def test_listing_credential_dir_rejected_entirely(self, app, repo):
        """目录本身就是凭证目录时整体拒绝，不能只靠逐条过滤。"""
        root, uid = repo
        aws_dir = os.path.join(root, ".aws")
        _write(root, ".aws/credentials", f"k={SECRET_AWS}")
        _write(root, ".aws/config", "[default]")

        assert os.path.isdir(aws_dir), "前置条件不成立：.aws 目录未建出"

        with app.app_context():
            result = execute_tool("list_dir", {"path": aws_dir}, user_id=uid)

        assert SECRET_AWS not in result
        payload = json.loads(result)
        assert "error" in payload, f"凭证目录应整体拒绝，实际: {payload}"
        assert "items" not in payload, "拒绝时不得返回任何条目"

    def test_normal_listing_unaffected(self, app, repo):
        root, uid = repo
        _write(root, "src/main.py", BENIGN_CONTENT)

        with app.app_context():
            result = execute_tool("list_dir", {"path": root}, user_id=uid)

        payload = json.loads(result)
        assert payload["items"], "正常目录应能列出内容"
        assert "hidden_sensitive_files" not in payload, (
            "没有敏感文件时不应出现该字段"
        )


# ============================================================
# 4. write_file / edit_file —— 篡改面
# ============================================================


class TestWriteEditGuard:
    def test_cannot_overwrite_dot_env(self, app, repo):
        """覆盖 .env 是提权路径：可写入恶意配置影响后续运行。"""
        root, uid = repo
        env_path = _write(root, ".env", f"ORIGINAL={SECRET_ENV}\n")

        with app.app_context():
            result = execute_tool(
                "write_file",
                {"path": env_path, "content": "PWNED=1\n"},
                user_id=uid,
            )

        assert "error" in json.loads(result), f"写入 .env 应被拒: {result[:300]}"
        with open(env_path, encoding="utf-8") as f:
            assert f.read() == f"ORIGINAL={SECRET_ENV}\n", "原文件不应被改动"

    def test_cannot_create_new_dot_env(self, app, repo):
        root, uid = repo
        target = os.path.join(root, ".env")
        assert not os.path.exists(target), "前置条件不成立：.env 已存在"

        with app.app_context():
            result = execute_tool(
                "write_file", {"path": target, "content": "X=1"}, user_id=uid
            )

        assert "error" in json.loads(result), f"创建 .env 应被拒: {result[:300]}"
        assert not os.path.exists(target), "被拒后不应留下文件"

    def test_cannot_edit_credentials_file(self, app, repo):
        root, uid = repo
        path = _write(root, ".aws/credentials", f"k={SECRET_AWS}\n")

        with app.app_context():
            result = execute_tool(
                "edit_file",
                {"path": path, "old_text": SECRET_AWS, "new_text": "PWNED"},
                user_id=uid,
            )

        assert "error" in json.loads(result), f"编辑凭证文件应被拒: {result[:300]}"
        with open(path, encoding="utf-8") as f:
            assert SECRET_AWS in f.read(), "原内容不应被改动"

    def test_normal_write_and_edit_still_work(self, app, repo):
        """反向对照：正常文件的写与改必须照常可用。"""
        root, uid = repo
        path = _write(root, "src/app.py", "x = 1\n")

        with app.app_context():
            r1 = execute_tool(
                "edit_file",
                {"path": path, "old_text": "x = 1", "new_text": "x = 2"},
                user_id=uid,
            )
            assert json.loads(r1).get("replaced") is True, f"正常编辑应成功: {r1}"

            r2 = execute_tool(
                "write_file", {"path": path, "content": BENIGN_CONTENT}, user_id=uid
            )
            assert json.loads(r2).get("status") == "success", f"正常写入应成功: {r2}"

        with open(path, encoding="utf-8") as f:
            assert f.read() == BENIGN_CONTENT


# ============================================================
# 5. run_shell working_dir —— 第三个绕过面
# ============================================================


class TestRunShellWorkingDirGuard:
    def test_cwd_inside_credential_dir_rejected(self, app, repo):
        """把 working_dir 挪进凭证目录 + 裸文件名命令 → 必须拒。

        修复前这条能读出 aws_secret_access_key：`credentials` 既不含 `/`
        也不以 `.` 开头，被 looks_like_path 短路放行。
        """
        root, uid = repo
        aws_dir = os.path.join(root, ".aws")
        cred_path = _write(root, ".aws/credentials", f"aws_secret={SECRET_AWS}\n")

        # 前置断言：文件确实在那里、确实含密钥
        assert os.path.isfile(cred_path), "前置条件不成立"
        with open(cred_path, encoding="utf-8") as f:
            assert SECRET_AWS in f.read(), "前置条件不成立：无密钥"

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": "cat credentials", "working_dir": aws_dir},
                user_id=uid,
            )

        _assert_secret_absent(result, SECRET_AWS, "run_shell(cwd=.aws)")

    def test_command_arg_still_blocked_in_normal_cwd(self, app, repo):
        """回归：正常 cwd 下 `cat .env` 仍被原有的关 4c 拦住。"""
        root, uid = repo
        _write(root, ".env", f"K={SECRET_ENV}\n")

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": "cat .env", "working_dir": root},
                user_id=uid,
            )

        _assert_secret_absent(result, SECRET_ENV, "run_shell(cat .env)")

    @pytest.mark.parametrize("name,secret", [
        ("id_rsa", SECRET_KEY),
        ("server.pem", SECRET_KEY),
        (".pgpass", SECRET_AWS),
        (".npmrc", SECRET_AWS),
    ])
    def test_bare_credential_filename_blocked_in_normal_cwd(
        self, app, repo, name, secret
    ):
        """第四个绕过面：正常 cwd + **裸文件名**命令。

        `cat id_rsa` 里的 `id_rsa` 既不含 `/` 也不以 `.` 开头，
        会被 _is_sensitive_token 的 looks_like_path 短路放行 ——
        原实现只有 `.env`（以 `.` 开头）侥幸被拦，私钥与证书全部漏网。
        实测日志为「Shell 命令执行完成: cat id_rsa」。

        ⚠️ 名单按「特征片段」而非「文件名语义」收录：`credentials.json`
        这类**不在名单内**是刻意的 —— `credentials` 若做子串匹配会误伤
        `credentials_manager.py` 等正常源码。它只在 `.aws/credentials`
        这种父目录段命中时被拦（见 test_cwd_inside_credential_dir_rejected）。
        """
        root, uid = repo
        path = _write(root, name, f"SECRET={secret}\n")

        # 前置断言：文件在仓库根、含密钥，且裸文件名确实指向它
        assert os.path.isfile(path), "前置条件不成立"
        with open(path, encoding="utf-8") as f:
            assert secret in f.read(), "前置条件不成立：无密钥"

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": f"cat {name}", "working_dir": root},
                user_id=uid,
            )

        _assert_secret_absent(result, secret, f"run_shell(cat {name})")

    def test_nested_credential_path_blocked_in_normal_cwd(self, app, repo):
        """cwd 正常，但命令参数带路径 `.aws/credentials` → 父目录段命中。"""
        root, uid = repo
        _write(root, ".aws/credentials", f"aws_secret={SECRET_AWS}\n")

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": "cat .aws/credentials", "working_dir": root},
                user_id=uid,
            )

        _assert_secret_absent(result, SECRET_AWS, "run_shell(cat .aws/credentials)")

    def test_normal_shell_in_repo_root_still_works(self, app, repo):
        """反向对照：正常命令在仓库根目录照常执行。"""
        root, uid = repo
        _write(root, "app.py", BENIGN_CONTENT)

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": "cat app.py", "working_dir": root},
                user_id=uid,
            )

        payload = json.loads(result)
        assert payload.get("returncode") == 0, f"正常命令应成功: {result[:300]}"
        assert BENIGN_CONTENT.strip() in payload.get("stdout", ""), (
            f"应读到正常文件内容: {result[:300]}"
        )

    def test_grep_shadow_in_normal_cwd_not_false_positive(self, app, repo):
        """cwd 正常时搜索 shadow 关键字不应被误杀。"""
        root, uid = repo
        _write(root, "style.css", ".a { box-shadow: 0 0 4px; }\n")

        with app.app_context():
            result = execute_tool(
                "run_shell",
                {"command": "grep -r shadow .", "working_dir": root},
                user_id=uid,
            )

        payload = json.loads(result)
        assert "error" not in payload, f"搜索 shadow 被误拦: {result[:300]}"


# ============================================================
# 6. 跨通道一致性 —— 本次修复的核心主张
# ============================================================


class TestPolicyDenialDoesNotTripBreaker:
    """安全拒绝不得计入熔断 —— 否则防护本身变成 DoS 开关。

    execute_tool 用 `'"error"' in result` 记失败，连续 5 次熔断 60 秒。
    若安全拒绝也计数，攻击者只要反复请求 `.env`（5 次调用，零成本）
    就能让 read_code_file 整体熔断，期间用户读任何正常代码都失败。
    """

    def test_repeated_denials_do_not_trip_breaker(self, app, repo):
        root, uid = repo
        env_path = _write(root, ".env", f"K={SECRET_ENV}\n")
        normal = _write(root, "app.py", BENIGN_CONTENT)

        with app.app_context():
            # 远超熔断阈值(5)的次数请求敏感文件
            for _ in range(12):
                denied = execute_tool(
                    "read_code_file", {"path": env_path}, user_id=uid
                )
                assert SECRET_ENV not in denied
                assert ts.POLICY_DENIED_MARKER in denied, (
                    f"安全拒绝必须带豁免标记，实际: {denied[:200]}"
                )

            # 鉴别力断言：熔断计数必须仍为 0（而非「未到阈值」）
            assert ts._tool_failure_counts["read_code_file"] == 0, (
                f"安全拒绝被计入失败: {dict(ts._tool_failure_counts)}"
            )

            # 正常读取必须仍然可用
            ok = execute_tool("read_code_file", {"path": normal}, user_id=uid)
            payload = json.loads(ok)
            assert payload.get("content") == BENIGN_CONTENT, (
                f"连续拒绝后正常读取被熔断: {ok[:200]}"
            )

    def test_real_failures_still_trip_breaker(self, app, repo):
        """反向验证豁免没有把熔断整个废掉：真失败照样计数。

        读一个不存在的正常文件属于工具失败，应当计入熔断。
        """
        root, uid = repo
        missing = os.path.join(root, "no_such_file.py")
        assert not os.path.exists(missing), "前置条件不成立"

        with app.app_context():
            for _ in range(ts.CIRCUIT_BREAKER_THRESHOLD):
                execute_tool("read_code_file", {"path": missing}, user_id=uid)

            assert ts._tool_failure_counts["read_code_file"] >= (
                ts.CIRCUIT_BREAKER_THRESHOLD
            ), f"真实失败未计入熔断: {dict(ts._tool_failure_counts)}"

            tripped = execute_tool("read_code_file", {"path": missing}, user_id=uid)
            assert "熔断" in tripped, f"熔断未生效: {tripped[:200]}"

    def test_shell_policy_denial_also_exempt(self, app, repo):
        """run_shell 的沙箱拒绝同样豁免（同一家族，不能只修一半）。"""
        root, uid = repo
        _write(root, ".env", f"K={SECRET_ENV}\n")

        with app.app_context():
            for _ in range(8):
                denied = execute_tool(
                    "run_shell",
                    {"command": "cat .env", "working_dir": root},
                    user_id=uid,
                )
                assert SECRET_ENV not in denied

            assert ts._tool_failure_counts["run_shell"] == 0, (
                f"沙箱拒绝被计入失败: {dict(ts._tool_failure_counts)}"
            )


class TestCrossChannelConsistency:
    """同一个敏感文件，任何通道都不该放行；同一个正常文件，任何通道都该放行。"""

    SENSITIVE = [".env", ".aws/credentials", "server.pem", "id_rsa"]
    BENIGN = ["app.py", "src/index.ts", "config/settings.json"]

    @pytest.mark.parametrize("rel", SENSITIVE)
    def test_no_channel_leaks_sensitive(self, app, repo, rel):
        root, uid = repo
        path = _write(root, rel, f"SECRET={SECRET_ENV}\n")

        with app.app_context():
            for tool, args in (
                ("read_code_file", {"path": path}),
                ("list_dir", {"path": path}),
            ):
                result = execute_tool(tool, args, user_id=uid)
                assert SECRET_ENV not in result, f"{tool} 经 {rel} 泄露密钥"

            shell_result = execute_tool(
                "run_shell",
                {"command": f"cat {os.path.basename(path)}",
                 "working_dir": os.path.dirname(path)},
                user_id=uid,
            )
            assert SECRET_ENV not in shell_result, f"run_shell 经 {rel} 泄露密钥"

    @pytest.mark.parametrize("rel", BENIGN)
    def test_every_channel_serves_benign(self, app, repo, rel):
        root, uid = repo
        path = _write(root, rel, BENIGN_CONTENT)

        with app.app_context():
            read = json.loads(
                execute_tool("read_code_file", {"path": path}, user_id=uid)
            )
            assert read.get("content") == BENIGN_CONTENT, f"{rel} 读取被误伤"

            listing = json.loads(
                execute_tool(
                    "list_dir", {"path": os.path.dirname(path)}, user_id=uid
                )
            )
            assert listing["items"], f"{rel} 所在目录列表被误伤"
