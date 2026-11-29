"""两窗口冲突走查脚本：对运行中的网站（gunicorn）发真实 HTTP 请求。

窗口 A = 剪辑员（帧条插帧/删帧/调序，含上传期间照常编辑）
窗口 B = 摄影师（开单、交件、重送）

用法：
    python scripts/live_walkthrough.py [base_url]
默认 http://127.0.0.1:8000
"""
import io
import struct
import sys
import zlib
import hashlib

import urllib.request
import urllib.parse
import urllib.error
import json

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def make_png(color):
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    w = h = 4
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class Client:
    """带 cookie 的极简 multipart 客户端（标准库，不引第三方依赖）。"""

    def __init__(self, base):
        self.base = base.rstrip("/")
        self.cookie = None

    def _request(self, path, data=None, headers=None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        if headers:
            for k, v in headers.items():
                req.add_header(k, v)
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            resp = urllib.request.urlopen(req)
        except urllib.error.HTTPError as e:
            resp = e
        sc = resp.headers.get("Set-Cookie")
        if sc:
            self.cookie = sc.split(";", 1)[0]
        # HTTPError 只有 .code，统一补一个 .status 方便断言
        if not hasattr(resp, "status"):
            resp.status = resp.code
        return resp

    def get(self, path):
        return self._request(path)

    def post_form(self, path, fields):
        body = urllib.parse.urlencode(fields).encode()
        return self._request(
            path, body, {"Content-Type": "application/x-www-form-urlencoded"}
        )

    def post_form_json(self, path, fields):
        body = urllib.parse.urlencode(fields).encode()
        resp = self._request(
            path, body,
            {"Content-Type": "application/x-www-form-urlencoded",
             "Accept": "application/json"},
        )
        return resp.status, json.loads(resp.read().decode() or "{}")

    def post_png(self, path, png, filename="n.png", accept_json=False, extra=None):
        boundary = "----walkthroughboundary42"
        parts = []
        for k, v in (extra or {}).items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
            f"Content-Type: image/png\r\n\r\n".encode()
            + png
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if accept_json:
            headers["Accept"] = "application/json"
        return self._request(path, body, headers)

    def shot_json(self, shot_id):
        return json.loads(self.get(f"/shots/{shot_id}.json").read())

    def order_json(self, order_id):
        return json.loads(self.get(f"/orders/{order_id}.json").read())

    def trio(self, shot_id, target_index):
        """取目标帧与前后紧邻帧的 id/sha，模拟摄影师页面读图后拿到的核对信息。"""
        frames = self.shot_json(shot_id)["frames"]
        rows = (frames[target_index - 1], frames[target_index], frames[target_index + 1])
        ids = [r["id"] for r in rows]
        shas = [r["sha256"] for r in rows]
        fields = {}
        for slot, fid, sha in zip(("prev", "target", "next"), ids, shas):
            fields[f"{slot}_id"] = str(fid)
            fields[f"{slot}_sha"] = sha
        return fields, ids, shas

    def open_order(self, shot_id, target_index):
        """走新开单入口：提交三帧 id + 读图哈希，返回 (状态码, JSON, 三帧 id, 三帧哈希)。"""
        fields, ids, shas = self.trio(shot_id, target_index)
        status, body = self.post_form_json(f"/shots/{shot_id}/orders", fields)
        return status, body, ids, shas


def check(label, cond, detail=""):
    mark = "✅" if cond else "❌"
    print(f"  {mark} {label}" + (f" —— {detail}" if detail else ""))
    if not cond:
        check.failed += 1


check.failed = 0


def main(base):
    editor = Client(base)      # 窗口 A
    photographer = Client(base)  # 窗口 B
    print("== 场景 0：建镜头、上传 6 帧 ==")
    editor.post_form("/shots", {"name": "走查镜头-雨巷"})
    html = editor.get("/").read().decode()
    shot_id = int(html.split('href="/shots/')[1].split('"')[0])
    colors = [(200, 20, 20), (220, 120, 20), (240, 220, 20),
              (20, 180, 60), (20, 80, 200), (140, 20, 200)]
    images = [make_png(c) for c in colors]
    for png in images:
        editor.post_png(f"/shots/{shot_id}/frames", png)
    data = editor.shot_json(shot_id)
    check("帧条 6 帧、位置连续 0..5",
          [f["position"] for f in data["frames"]] == list(range(6)))

    print("== 场景 1：摄影师核对三张图后，以第 3 帧为目标开单（身份+哈希）==")
    status, body, trio_ids, trio_shas = photographer.open_order(shot_id, 2)
    check("开单返回 created", status == 200 and body.get("created") is True, str(body))
    order_id = body["order_id"]
    order = photographer.order_json(order_id)
    snap_hashes = [s["sha256"] for s in order["snapshots"]]
    check("留档三帧 = 帧条第2/3/4帧原图",
          snap_hashes == [hashlib.sha256(images[i]).hexdigest() for i in (1, 2, 3)])
    check("留档三帧 frame_id = 摄影师核对的三帧",
          [s["frame_id"] for s in order["snapshots"]] == trio_ids)

    print("== 场景 1b：旧页选第二帧，别窗在最前面插帧 —— 仍锁定摄影师看过的三帧 ==")
    # 摄影师在新镜头上复现：先在当前帧条记下第 3 帧（index 2）三帧身份
    _, stale_ids, stale_shas = photographer.trio(shot_id, 2)
    editor.post_png(f"/shots/{shot_id}/frames", make_png((12, 120, 240)),
                    extra={"position": "0"})  # 别窗在最前面插帧
    # 用插帧前记下的三帧身份/哈希开单
    fields = {}
    for slot, fid, sha in zip(("prev", "target", "next"), stale_ids, stale_shas):
        fields[f"{slot}_id"] = str(fid)
        fields[f"{slot}_sha"] = sha
    st, body2 = photographer.post_form_json(f"/shots/{shot_id}/orders", fields)
    check("前插帧后身份开单成功、不串到别的帧",
          st == 200 and body2.get("created") is True, str(body2))
    order_b = photographer.order_json(body2["order_id"])
    check("留档仍是插帧前摄影师看过的三张图",
          [s["frame_id"] for s in order_b["snapshots"]] == stale_ids
          and [s["sha256"] for s in order_b["snapshots"]] == stale_shas)

    print("== 场景 2：上传/读图期间照常剪辑 —— 末尾插帧、删首帧、整体调序 ==")
    editor.post_png(f"/shots/{shot_id}/frames", make_png((9, 9, 9)))          # 末尾插帧
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    editor.post_form(f"/frames/{ids[0]}/delete", {})                            # 删首帧
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    # 末帧挪到最前：开单三帧仍相邻且原图未动
    boundary_enc = urllib.parse.urlencode([("order", str(ids[-1]))] +
                                          [("order", str(i)) for i in ids[:-1]])
    req = urllib.request.Request(base + f"/shots/{shot_id}/reorder",
                                 data=boundary_enc.encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Cookie": editor.cookie or ""}, method="POST")
    urllib.request.urlopen(req).read()
    order = photographer.order_json(order_id)
    check("剪辑期间补拍单仍为待交件，三张原图留档不变",
          order["status"] == "open"
          and [s["sha256"] for s in order["snapshots"]] == snap_hashes)

    print("== 场景 3：摄影师交件 —— 三帧仍相邻且为原图，应通过并替换 ==")
    new_png = make_png((255, 255, 255))
    resp = photographer.post_png(f"/orders/{order_id}/submit", new_png, accept_json=True)
    verdict = json.loads(resp.read())
    check("判定 matched", verdict["status"] == "matched", verdict.get("detail", ""))
    hashes_now = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    check("目标帧已替换为新图", hashlib.sha256(new_png).hexdigest() in hashes_now)
    # 找到目标 frame_id 对应位置，确认前后仍是开单原图
    target_frame = order["snapshots"][1]["frame_id"]
    frames = editor.shot_json(shot_id)["frames"]
    pos = next(i for i, f in enumerate(frames) if f["id"] == target_frame)
    check("目标帧前后仍是开单时的原图",
          frames[pos - 1]["sha256"] == snap_hashes[0]
          and frames[pos + 1]["sha256"] == snap_hashes[2])

    print("== 场景 3b：别窗交件换图后，旧页再开单 —— 哈希对不上，拒绝且不建单 ==")
    # 找一个当前未被任何单占用、首尾之外的中间帧（取 index 1）
    before_orders = [o["id"] for o in editor.shot_json(shot_id)["orders"]]
    _, swap_ids, swap_shas = photographer.trio(shot_id, 1)
    # 别窗对这三帧开单并交件，把目标帧换成新图（frame_id 不变、内容变了）
    st, swap_open, _, _ = photographer.open_order(shot_id, 1)
    check("别窗先开单成功", st == 200 and swap_open.get("created") is True)
    swap_order_id = swap_open["order_id"]
    resp = photographer.post_png(f"/orders/{swap_order_id}/submit",
                                 make_png((200, 0, 160)), accept_json=True)
    check("别窗交件 matched 并换图", json.loads(resp.read())["status"] == "matched")
    live_rows = {f["id"]: f for f in editor.shot_json(shot_id)["frames"]}
    check("目标帧图确已被换（sha 与旧页所见不同）",
          live_rows[swap_ids[1]]["sha256"] != swap_shas[1])
    # 摄影师用换图前的旧页信息确认开新单
    stale_fields = {}
    for slot, fid, sha in zip(("prev", "target", "next"), swap_ids, swap_shas):
        stale_fields[f"{slot}_id"] = str(fid)
        stale_fields[f"{slot}_sha"] = sha
    st, body_swap = photographer.post_form_json(
        f"/shots/{shot_id}/orders", stale_fields)
    check("换图后旧页开单被拒（409、不建单）",
          st == 409 and body_swap.get("created") is False
          and "目标" in body_swap.get("error", ""), str(body_swap))
    after_orders = [o["id"] for o in editor.shot_json(shot_id)["orders"]]
    check("没有新增补拍单", after_orders == before_orders + [swap_order_id])

    print("== 场景 4：重送不改变结果（幂等）==")
    other_png = make_png((1, 1, 1))
    resp = photographer.post_png(f"/orders/{order_id}/submit", other_png, accept_json=True)
    verdict2 = json.loads(resp.read())
    check("重送回报原结果且标记 replayed",
          verdict2["status"] == "matched" and verdict2.get("replayed") is True)
    order = photographer.order_json(order_id)
    check("单上留档新图仍是第一张", order["new_sha256"] == hashlib.sha256(new_png).hexdigest())

    print("== 场景 5：第二单 —— 剪辑员在三帧中间插帧，交件应不通过、帧条不动 ==")
    # 重新以当前第 3 帧开单（新身份入口）
    st, o2body, _, _ = photographer.open_order(shot_id, 2)
    check("第二单开单成功", st == 200 and o2body.get("created") is True)
    order2_id = o2body["order_id"]
    before = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    editor.post_png(f"/shots/{shot_id}/frames", make_png((77, 77, 77)),
                    extra={"position": "2"})  # 插到目标帧前，三帧被拆散
    resp = photographer.post_png(f"/orders/{order2_id}/submit",
                                 make_png((0, 0, 0)), accept_json=True)
    verdict3 = json.loads(resp.read())
    check("判定 mismatch", verdict3["status"] == "mismatch", verdict3.get("detail", ""))
    after = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    # 插帧后帧条 = 旧帧条在位置 2 处多了一张新图，其余图与次序完全不变
    inserted = hashlib.sha256(make_png((77, 77, 77))).hexdigest()
    check("帧条仅多了插入帧，其余照旧",
          after == before[:2] + [inserted] + before[2:])
    # 精确校验：交回的新图没有混入帧条
    check("交回的新图未进入帧条",
          hashlib.sha256(make_png((0, 0, 0))).hexdigest() not in after)
    order2 = photographer.order_json(order2_id)
    check("新图留在单上可复看",
          order2["new_sha256"] == hashlib.sha256(make_png((0, 0, 0))).hexdigest()
          and photographer.get(f"/orders/{order2_id}/new-raw").status == 200)

    print("== 场景 5b：确认前一帧被删 / 三帧被插散 —— 开单直接拒绝、不建单 ==")
    # (a) 等确认期间删掉目标帧
    _, del_ids, del_shas = photographer.trio(shot_id, 2)
    editor.post_form(f"/frames/{del_ids[1]}/delete", {})
    f_del = {}
    for slot, fid, sha in zip(("prev", "target", "next"), del_ids, del_shas):
        f_del[f"{slot}_id"] = str(fid)
        f_del[f"{slot}_sha"] = sha
    st, body_del = photographer.post_form_json(f"/shots/{shot_id}/orders", f_del)
    check("目标帧被删 → 409 提示重选",
          st == 409 and "删除" in body_del.get("error", ""), str(body_del))

    print("== 场景 6：调序冲突 —— 把三帧调散后交第三单 ==")
    st, o3body, _, _ = photographer.open_order(shot_id, 2)
    check("第三单开单成功", st == 200 and o3body.get("created") is True)
    order3_id = o3body["order_id"]
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    moved = [ids[0], ids[2], ids[1]] + ids[3:]  # 交换第2、3帧
    body = urllib.parse.urlencode([("order", str(i)) for i in moved]).encode()
    req = urllib.request.Request(base + f"/shots/{shot_id}/reorder", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Cookie": editor.cookie or ""}, method="POST")
    urllib.request.urlopen(req).read()
    resp = photographer.post_png(f"/orders/{order3_id}/submit",
                                 make_png((5, 5, 5)), accept_json=True)
    verdict4 = json.loads(resp.read())
    check("调散后判定 mismatch 且原因指明次序",
          verdict4["status"] == "mismatch" and "次序" in verdict4["detail"])

    print("== 场景 6b：确认前三帧被调序拆散 —— 开单拒绝、不建单 ==")
    _, ro_ids, ro_shas = photographer.trio(shot_id, 2)
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    # 把目标帧与前一帧交换（需在当前帧条上操作）
    ti = ids.index(ro_ids[1])
    swapped = ids[:]
    swapped[ti - 1], swapped[ti] = swapped[ti], swapped[ti - 1]
    body = urllib.parse.urlencode([("order", str(i)) for i in swapped]).encode()
    req = urllib.request.Request(base + f"/shots/{shot_id}/reorder", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Cookie": editor.cookie or ""}, method="POST")
    urllib.request.urlopen(req).read()
    f_ro = {}
    for slot, fid, sha in zip(("prev", "target", "next"), ro_ids, ro_shas):
        f_ro[f"{slot}_id"] = str(fid)
        f_ro[f"{slot}_sha"] = sha
    st, body_ro = photographer.post_form_json(f"/shots/{shot_id}/orders", f_ro)
    check("调散后开单 → 409 且原因指明次序",
          st == 409 and "次序" in body_ro.get("error", ""), str(body_ro))

    print("== 场景 7：无效文件不消费补拍单 ==")
    st, o4body, _, _ = photographer.open_order(shot_id, 2)
    check("第四单开单成功", st == 200 and o4body.get("created") is True)
    order4_id = o4body["order_id"]
    bad = photographer.post_png(f"/orders/{order4_id}/submit", b"not-png-data", accept_json=True)
    check("非 PNG 返回 400", bad.status == 400)
    check("单仍为待交件", photographer.order_json(order4_id)["status"] == "open")
    # 同一张单随后交有效 PNG 仍可正常判定（证明无效件没有消费它）
    resp = photographer.post_png(f"/orders/{order4_id}/submit",
                                 make_png((6, 6, 6)), accept_json=True)
    verdict5 = json.loads(resp.read())
    check("随后交有效 PNG 仍被受理并出结论", verdict5["status"] in ("matched", "mismatch"))

    print()
    if check.failed:
        print(f"走查完成：{check.failed} 项未通过")
        sys.exit(1)
    print("走查完成：全部通过 ✅")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
