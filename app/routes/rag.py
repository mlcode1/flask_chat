from flask import Blueprint, request, jsonify, current_app, g
from app.services import rag_service
from app.services.auth_service import login_required

rag_bp = Blueprint("rag", __name__)


# ⚠️ 本文件所有接口都必须 @login_required。
# 原因：RAG 数据是用户私有资源，而 service 层的权限判断依赖 user_id。
# 原来这里写的是 `user.id if user else None`，未登录时传 None 下去，
# 而 service 层当时的写法是「user_id 为 None 就不过滤」→ 未登录反而能看到
# 所有人的文档、删任何人的文档、搜全库。service 层已改成 fail-closed，
# 这里再补认证装饰器，让匿名请求直接得到 401 而不是静默空结果。
# 前端 knowledge.js 的 authFetch 已经带 Authorization 头，不影响现有功能。


@rag_bp.route("/api/documents/upload", methods=["POST"])
@login_required
def upload_document():
    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    if not rag_service.allowed_file(file.filename):
        return jsonify({"error": f"不支持的文件类型，支持: {', '.join(rag_service.ALLOWED_EXTENSIONS)}"}), 400

    try:
        doc = rag_service.process_and_store(file, user_id=g.current_user.id)
        return jsonify({
            "id": doc.id,
            "filename": doc.filename,
            "file_type": doc.file_type,
            "chunk_count": doc.chunk_count,
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"处理文件失败: {str(e)}"}), 500


@rag_bp.route("/api/documents")
@login_required
def list_documents():
    docs = rag_service.list_documents(user_id=g.current_user.id)
    return jsonify(docs)


@rag_bp.route("/api/documents/<int:doc_id>", methods=["DELETE"])
@login_required
def delete_document(doc_id):
    if rag_service.delete_document(doc_id, user_id=g.current_user.id):
        return jsonify({"status": "deleted"})
    return jsonify({"error": "文档不存在"}), 404


@rag_bp.route("/api/documents/search", methods=["POST"])
@login_required
def search_documents():
    data = request.get_json()
    query = data.get("query", "").strip()
    if not query:
        return jsonify({"error": "搜索内容不能为空"}), 400

    top_k = data.get("top_k", current_app.config["RAG_TOP_K"])
    results = rag_service.search(query, top_k=top_k, user_id=g.current_user.id)
    return jsonify(results)
