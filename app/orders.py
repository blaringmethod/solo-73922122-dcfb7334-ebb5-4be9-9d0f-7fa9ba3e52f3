"""补拍单：开单（锁三张原图）、交件判定、原图/新图/结论留档。

并发要点（摄影师镜头页开单入口）：
- 摄影师页面可能是旧的：另一窗口在最前面插帧会让「第 N 帧」指向别的帧，
  交件换图会让某个 frame_id 的内容变成摄影师没看过的图。
- 因此开单不再按 position 选帧，而是由页面提交三张图的 frame_id（身份）
  与读图时看到的 sha256（内容）；服务端在 BEGIN IMMEDIATE 事务内重新核验：
  三帧都还在、仍按原次序紧邻、内容哈希未变，才建单并 BLOB 留档，
  任一条件不满足就要求重选，本次不建单。
"""
from flask import Blueprint
from flask import abort
from flask import current_app
from flask import flash
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import url_for

from .db import get_db
from .db import immediate_transaction
from .images import ImageError
from .images import sha256_hex
from .images import validate_png

bp = Blueprint("orders", __name__)

SNAPSHOT_SLOTS = (("prev", -1), ("target", 0), ("next", 1))


def get_order_or_404(db, order_id):
    row = db.execute(
        "SELECT o.*, s.name AS shot_name FROM reshoot_order o "
        "JOIN shot s ON s.id=o.shot_id WHERE o.id=?",
        (order_id,),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def snapshots(db, order_id):
    return db.execute(
        "SELECT * FROM order_snapshot WHERE order_id=? ORDER BY rowid", (order_id,)
    ).fetchall()


def wants_json():
    """是否走 JSON 应答（API/脚本），否则走 HTML 重定向 + flash（网页表单）。

    显式信号：.json 端点，或调用方把 application/json 作为首选且不接受 HTML。
    浏览器普通表单/导航的 Accept 首选是 text/html，故始终走 HTML 分支；
    不能只凭 Accept「包含」application/json 判定——浏览器 fetch 默认就带它。
    """
    if request.path.endswith(".json"):
        return True
    return (
        request.accept_mimetypes.best == "application/json"
        and not request.accept_mimetypes.accept_html
    )


def load_trio_by_ids(tx, frame_ids):
    """按 frame_id 取三帧，返回 {slot: row|None}（保持 prev/target/next 语义）。"""
    return {
        slot: tx.execute("SELECT * FROM frame WHERE id=?", (fid,)).fetchone()
        for slot, fid in zip(("prev", "target", "next"), frame_ids)
    }


def validate_trio(tx, shot_id, frame_ids, expected_sha, hash_tail="核对时看到的原图"):
    """核对摄影师确认时看到的三帧此刻是否仍可作为开单/交件依据。

    frame_ids / expected_sha 均按 (prev, target, next) 次序给出。
    expected_sha 为 None 时跳过内容哈希比对（预留；交件基线来自快照表）。
    hash_tail 控制哈希不符时的提示尾句，区分开单/交件两个场景。
    返回 (live, reasons)：live 为 {slot: row|None}，reasons 为空即通过。
    判定只认三帧自身的 id 相邻关系与内容，不依赖固定位置，
    所以镜头别处插帧、删帧、整体调序不影响结论。
    """
    if len(frame_ids) != 3 or len(set(frame_ids)) != 3:
        return {}, ["三帧编号缺失或重复，无法核对"]
    live = load_trio_by_ids(tx, frame_ids)
    reasons = []
    for slot in ("prev", "target", "next"):
        if live[slot] is None:
            reasons.append(f"{_slot_label(slot)}一帧已从帧条删除")

    if not reasons:
        p, t, n = live["prev"], live["target"], live["next"]
        if not (p["shot_id"] == t["shot_id"] == n["shot_id"] == shot_id):
            reasons.append("三帧已不属于同一镜头")
        elif not (
            t["position"] == p["position"] + 1
            and n["position"] == t["position"] + 1
        ):
            reasons.append("三帧已不相邻或次序改变")
        if not reasons and expected_sha is not None:
            for slot, seen_hash in zip(("prev", "target", "next"), expected_sha):
                if live[slot]["sha256"] != seen_hash:
                    reasons.append(f"{_slot_label(slot)}帧图已不是{hash_tail}")
    return live, reasons


def _open_conflict(shot_id, message):
    """开单核对失败：JSON 返回 409，HTML 回闪错误并回到镜头页，本次不建单。"""
    if wants_json():
        return jsonify(created=False, error=message), 409
    flash(message, "error")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/orders/<int:order_id>")
def order_detail(order_id):
    db = get_db()
    order = get_order_or_404(db, order_id)
    snaps = snapshots(db, order_id)
    return render_template("order.html", order=order, snapshots=snaps)


@bp.route("/orders/<int:order_id>.json")
def order_json(order_id):
    db = get_db()
    order = get_order_or_404(db, order_id)
    snaps = [
        {
            "slot": s["slot"],
            "frame_id": s["frame_id"],
            "position": s["position"],
            "sha256": s["sha256"],
            "image_url": url_for("orders.snapshot_image", snapshot_id=s["id"]),
        }
        for s in snapshots(db, order_id)
    ]
    data = dict(order)
    data.pop("new_content", None)
    data["new_image_url"] = (
        url_for("orders.new_image", order_id=order_id) if order["new_content"] else None
    )
    if order["new_sha256"] is not None:
        data["new_sha256"] = order["new_sha256"]
    data["snapshots"] = snaps
    return jsonify(data)


@bp.route("/shots/<int:shot_id>/orders", methods=["POST"])
def open_order(shot_id):
    """摄影师核对三张图后开单。

    页面提交三张图的 frame_id（prev/target/next）与读图时看到的 sha256，
    服务端在立即事务内重新核验三帧仍在、仍按原次序紧邻、内容未变，
    才把三帧 BLOB 复制进 order_snapshot 留档并建单；否则提示重选、不建单。
    """
    raw_ids = [
        request.form.get("prev_id", type=int),
        request.form.get("target_id", type=int),
        request.form.get("next_id", type=int),
    ]
    seen_sha = [
        (request.form.get("prev_sha") or "").strip(),
        (request.form.get("target_sha") or "").strip(),
        (request.form.get("next_sha") or "").strip(),
    ]
    if any(fid is None for fid in raw_ids) or any(not h for h in seen_sha):
        return _open_conflict(
            shot_id, "开单信息不完整（缺少三帧编号或核对哈希），请重选目标帧后再开单。"
        )

    db = get_db()
    with immediate_transaction(db) as tx:
        if tx.execute("SELECT 1 FROM shot WHERE id=?", (shot_id,)).fetchone() is None:
            abort(404)

        live, reasons = validate_trio(tx, shot_id, raw_ids, seen_sha)
        if reasons:
            return _open_conflict(
                shot_id,
                "三帧核对未通过，请重选目标帧后再开单：" + "；".join(reasons) + "。本次未建单。",
            )
        trio = [live["prev"], live["target"], live["next"]]

        cur = tx.execute(
            "INSERT INTO reshoot_order(shot_id, target_position) VALUES(?,?)",
            (shot_id, live["target"]["position"]),
        )
        order_id = cur.lastrowid
        for (slot, _offset), frame in zip(SNAPSHOT_SLOTS, trio):
            tx.execute(
                "INSERT INTO order_snapshot"
                "(order_id, slot, frame_id, position, content, sha256) "
                "VALUES(?,?,?,?,?,?)",
                (
                    order_id,
                    slot,
                    frame["id"],
                    frame["position"],
                    frame["content"],
                    frame["sha256"],
                ),
            )

    if wants_json():
        return jsonify(created=True, order_id=order_id)
    flash(f"补拍单 #{order_id} 已开，三张核对图已留档。")
    return redirect(url_for("orders.order_detail", order_id=order_id))


@bp.route("/orders/<int:order_id>/submit", methods=["POST"])
def submit(order_id):
    """交回一张 PNG。

    规则：
    - 每单只认第一张有效 PNG；若单已判定，重送一律回报原结果（不重判、不替换）。
    - 未判定时，无效文件（空/超 2 MiB/非 PNG）直接报错，单仍保持 open。
    - 判定与帧条替换在同一个 BEGIN IMMEDIATE 事务内一起生效；
      对不上时只把新图留在单上，帧条不动。
    """
    file = request.files.get("image")
    if file is None or file.filename == "":
        return _reject(order_id, "请选择一张 PNG 图片。")

    db = get_db()
    with immediate_transaction(db) as tx:
        order = tx.execute(
            "SELECT * FROM reshoot_order WHERE id=?", (order_id,)
        ).fetchone()
        if order is None:
            abort(404)

        # 已判定：重送照报原结果
        if order["status"] != "open":
            result = {
                "order_id": order_id,
                "status": order["status"],
                "detail": order["detail"],
                "new_sha256": order["new_sha256"],
                "replayed": True,
            }
            if wants_json():
                return jsonify(result)
            flash(f"该单已判定为「{_status_label(order['status'])}」，重送不改变结果。")
            return redirect(url_for("orders.order_detail", order_id=order_id))

        data = file.read()
        try:
            validate_png(data, current_app.config["MAX_IMAGE_BYTES"])
        except ImageError as exc:
            return _reject(order_id, str(exc))
        digest = sha256_hex(data)
        snaps = tx.execute(
            "SELECT * FROM order_snapshot WHERE order_id=? ORDER BY rowid", (order_id,)
        ).fetchall()
        snap = {s["slot"]: s for s in snaps}
        target_snap = snap["target"]

        # 用开单时的 frame_id 找三帧（别处增删不影响），哈希基线取开单留档
        frame_ids = [snap[slot]["frame_id"] for slot in ("prev", "target", "next")]
        baseline_sha = [snap[slot]["sha256"] for slot in ("prev", "target", "next")]
        live, reasons = validate_trio(
            tx, order["shot_id"], frame_ids, baseline_sha, hash_tail="开单时的原图"
        )
        matched = not reasons

        if matched:
            tx.execute(
                "UPDATE frame SET content=?, sha256=? WHERE id=?",
                (data, digest, target_snap["frame_id"]),
            )
            status, detail = (
                "matched",
                "三帧仍按原次序相邻且均为开单原图，目标帧已替换为新图。",
            )
        else:
            status, detail = "mismatch", "核对未通过：" + "；".join(reasons) + "。新图留单复看，帧条未改动。"

        tx.execute(
            "UPDATE reshoot_order SET status=?, detail=?, new_content=?, "
            "new_sha256=?, submitted_at=datetime('now'), decided_at=datetime('now') "
            "WHERE id=?",
            (status, detail, data, digest, order_id),
        )

    result = {
        "order_id": order_id,
        "status": status,
        "detail": detail,
        "new_sha256": digest,
        "replayed": False,
    }
    if wants_json():
        return jsonify(result)
    flash(f"交件判定：{_status_label(status)}。{detail}")
    return redirect(url_for("orders.order_detail", order_id=order_id))


def _reject(order_id, message):
    """无效文件：不消费这一单，HTML 回显错误，JSON 返回 400。"""
    if wants_json():
        return jsonify(order_id=order_id, status="open", error=message), 400
    flash(message, "error")
    return redirect(url_for("orders.order_detail", order_id=order_id))


@bp.route("/snapshots/<int:snapshot_id>/raw")
def snapshot_image(snapshot_id):
    db = get_db()
    row = db.execute(
        "SELECT content FROM order_snapshot WHERE id=?", (snapshot_id,)
    ).fetchone()
    if row is None:
        abort(404)
    return current_app.response_class(
        row["content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


@bp.route("/orders/<int:order_id>/new-raw")
def new_image(order_id):
    db = get_db()
    row = db.execute(
        "SELECT new_content FROM reshoot_order WHERE id=?", (order_id,)
    ).fetchone()
    if row is None:
        abort(404)
    if row["new_content"] is None:
        abort(404)
    return current_app.response_class(
        row["new_content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


def _status_label(status):
    return {"open": "待交件", "matched": "核对通过已替换", "mismatch": "核对未通过"}.get(
        status, status
    )


def _slot_label(slot):
    return {"prev": "前", "target": "目标", "next": "后一"}[slot]
