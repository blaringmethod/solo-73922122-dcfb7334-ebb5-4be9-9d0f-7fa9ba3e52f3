"""补拍台端到端测试：unittest + Flask 测试客户端，不依赖外部服务。

覆盖：
- 帧条上传/插帧/删帧/调序、24 帧上限、2 MiB / PNG 校验
- 开单冻结三帧、首尾帧不可开单
- 交件通过（含别处改动后仍通过）、不通过的各种情形、只认第一张有效 PNG、重送幂等
- 替换与结论同事务、重启后留档可核对
"""
import io
import os
import struct
import tempfile
import unittest
import zlib

from werkzeug.datastructures import MultiDict

from app import create_app

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def make_png(color=(255, 0, 0), width=4, height=4, pad=0):
    """用最小的有效 PNG 结构手工造图（真彩色，每行含 filter 字节）。

    pad: 在 IEND 后追加的空字节数，用于造出超过 2 MiB 但仍是合法 PNG 的文件
    （PNG 规范要求解码器忽略 IEND 之后的内容）。
    """
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b""
    for y in range(height):
        raw += b"\x00" + bytes(color) * width
    idat = zlib.compress(raw)
    return (
        PNG_SIG
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
        + b"\x00" * pad
    )


def upload(client, path, data, filename="f.png", extra=None):
    form = {"image": (io.BytesIO(data), filename)}
    if extra:
        form.update(extra)
    return client.post(path, data=form, content_type="multipart/form-data",
                       follow_redirects=True)


def frame_hashes(client, shot_id):
    data = client.get(f"/shots/{shot_id}.json").get_json()
    return [f["sha256"] for f in data["frames"]]


def frame_ids(client, shot_id):
    data = client.get(f"/shots/{shot_id}.json").get_json()
    return [f["id"] for f in data["frames"]]


def frame_rows(client, shot_id):
    return client.get(f"/shots/{shot_id}.json").get_json()["frames"]


def open_order_for(client, shot_id, target_index, accept_json=False, extra=None):
    """以帧条第 target_index 帧（0 基）为目标走新开单入口。

    提交 prev/target/next 三个 frame_id 与读图时看到的 sha256，
    模拟摄影师核对三张图后确认。
    """
    rows = frame_rows(client, shot_id)
    prev, target, nxt = rows[target_index - 1], rows[target_index], rows[target_index + 1]
    form = {
        "prev_id": str(prev["id"]),
        "target_id": str(target["id"]),
        "next_id": str(nxt["id"]),
        "prev_sha": prev["sha256"],
        "target_sha": target["sha256"],
        "next_sha": nxt["sha256"],
    }
    if extra:
        form.update(extra)
    headers = {"Accept": "application/json"} if accept_json else {}
    return client.post(
        f"/shots/{shot_id}/orders", data=form, headers=headers,
        follow_redirects=not accept_json,
    )


class ReshootTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.app = create_app({"TESTING": True, "DB_PATH": self.db_path})
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def create_shot(self, name="测试镜头"):
        rv = self.client.post("/shots", data={"name": name}, follow_redirects=True)
        self.assertEqual(rv.status_code, 200)
        from app.db import get_db
        with self.app.app_context():
            return get_db().execute(
                "SELECT id FROM shot WHERE name=? ORDER BY id DESC LIMIT 1", (name,)
            ).fetchone()["id"]

    def seed_shot(self, n=5):
        """建镜头并按颜色造 n 帧，返回 (shot_id, [png bytes...])。"""
        shot_id = self.create_shot()
        images = []
        for i in range(n):
            png = make_png((i * 40 % 256, 10, 200 - i * 30 % 200))
            images.append(png)
            self.assertEqual(upload(self.client, f"/shots/{shot_id}/frames", png).status_code, 200)
        return shot_id, images

    # ---------- 帧条规则 ----------

    def test_01_upload_and_list(self):
        shot_id, images = self.seed_shot(3)
        self.assertEqual(len(frame_hashes(self.client, shot_id)), 3)
        data = self.client.get(f"/shots/{shot_id}.json").get_json()
        self.assertEqual([f["position"] for f in data["frames"]], [0, 1, 2])

    def test_02_reject_non_png(self):
        shot_id = self.create_shot()
        rv = upload(self.client, f"/shots/{shot_id}/frames", b"not a png", "x.png")
        self.assertIn("只接受 PNG", rv.get_data(as_text=True))
        self.assertEqual(frame_hashes(self.client, shot_id), [])
        # 损坏 PNG（有签名但无 IHDR）
        rv = upload(self.client, f"/shots/{shot_id}/frames", PNG_SIG + b"\x00" * 10)
        self.assertIn("PNG 文件损坏", rv.get_data(as_text=True))

    def test_03_reject_oversize(self):
        shot_id = self.create_shot()
        # 2 MiB 业务上限：合法 PNG 但体积超限 → 路由层校验拦下，不入库
        oversized_valid = make_png(pad=2 * 1024 * 1024)
        rv = upload(self.client, f"/shots/{shot_id}/frames", oversized_valid)
        self.assertIn("2 MiB", rv.get_data(as_text=True))
        self.assertEqual(frame_hashes(self.client, shot_id), [])
        # 超过请求体硬上限（3 MiB）→ 框架直接 413，错误页提示 2 MiB 限制
        rv = upload(self.client, f"/shots/{shot_id}/frames",
                    make_png(pad=3 * 1024 * 1024 + 1))
        self.assertEqual(rv.status_code, 413)
        self.assertIn("2 MiB", rv.get_data(as_text=True))
        self.assertEqual(frame_hashes(self.client, shot_id), [])

    def test_03b_boundary_exactly_2mib_accepted(self):
        shot_id = self.create_shot()
        limit = 2 * 1024 * 1024
        exactly = make_png(pad=limit - len(make_png()))
        self.assertEqual(len(exactly), limit)
        rv = upload(self.client, f"/shots/{shot_id}/frames", exactly)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(frame_hashes(self.client, shot_id)), 1)
        one_more_byte = make_png(pad=limit - len(make_png()) + 1)
        rv = upload(self.client, f"/shots/{shot_id}/frames", one_more_byte)
        self.assertIn("2 MiB", rv.get_data(as_text=True))
        self.assertEqual(len(frame_hashes(self.client, shot_id)), 1)

    def test_03c_empty_upload_rejected(self):
        shot_id = self.create_shot()
        rv = self.client.post(
            f"/shots/{shot_id}/frames",
            data={"image": (io.BytesIO(b""), "empty.png")},
            content_type="multipart/form-data", follow_redirects=True,
        )
        self.assertIn("未收到图片文件", rv.get_data(as_text=True))

    def test_04_max_24_frames(self):
        shot_id = self.create_shot()
        for _ in range(24):
            self.assertEqual(
                upload(self.client, f"/shots/{shot_id}/frames", make_png()).status_code, 200
            )
        rv = upload(self.client, f"/shots/{shot_id}/frames", make_png())
        self.assertIn("24 帧上限", rv.get_data(as_text=True))
        self.assertEqual(len(frame_hashes(self.client, shot_id)), 24)

    def test_05_insert_moves_positions(self):
        shot_id, images = self.seed_shot(3)
        original = frame_hashes(self.client, shot_id)
        new_png = make_png((1, 200, 90))
        upload(self.client, f"/shots/{shot_id}/frames", new_png,
               extra={"position": "1"})
        now = frame_hashes(self.client, shot_id)
        import hashlib
        self.assertEqual(len(now), 4)
        self.assertEqual(now[1], hashlib.sha256(new_png).hexdigest())
        self.assertEqual(now[0], original[0])
        self.assertEqual(now[2:], original[1:])

    def test_06_delete_compacts_positions(self):
        shot_id, images = self.seed_shot(4)
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[1]}/delete", follow_redirects=True)
        data = self.client.get(f"/shots/{shot_id}.json").get_json()
        self.assertEqual([f["position"] for f in data["frames"]], [0, 1, 2])
        self.assertEqual([f["id"] for f in data["frames"]],
                         [ids[0], ids[2], ids[3]])

    def test_07_reorder(self):
        shot_id, images = self.seed_shot(4)
        ids = frame_ids(self.client, shot_id)
        new_order = [ids[3], ids[0], ids[2], ids[1]]
        rv = self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(i)) for i in new_order]),
            follow_redirects=True,
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(frame_ids(self.client, shot_id), new_order)
        data = self.client.get(f"/shots/{shot_id}.json").get_json()
        self.assertEqual([f["position"] for f in data["frames"]], [0, 1, 2, 3])

    def test_08_reorder_with_stale_list_rejected(self):
        shot_id, _ = self.seed_shot(3)
        ids = frame_ids(self.client, shot_id)
        rv = self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(i)) for i in ids[:2]]),
            follow_redirects=True,
        )
        self.assertIn("不一致", rv.get_data(as_text=True))
        self.assertEqual(frame_ids(self.client, shot_id), ids)

    # ---------- 开单 ----------

    def test_09_open_order_snapshots_three(self):
        shot_id, images = self.seed_shot(5)
        rv = open_order_for(self.client, shot_id, 2)
        self.assertIn("补拍单 #1 已开", rv.get_data(as_text=True))
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "open")
        self.assertEqual([s["slot"] for s in order["snapshots"]],
                         ["prev", "target", "next"])
        import hashlib
        self.assertEqual(
            [s["sha256"] for s in order["snapshots"]],
            [hashlib.sha256(images[i]).hexdigest() for i in (1, 2, 3)],
        )
        # target_position 记录的是建单瞬间目标帧的实际位置（身份建单，不依赖页面旧序号）
        self.assertEqual(order["target_position"], 2)

    def test_09b_open_order_json_returns_order_id(self):
        shot_id, _ = self.seed_shot(5)
        rv = open_order_for(self.client, shot_id, 2, accept_json=True)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json(), {"created": True, "order_id": 1})

    def test_10_first_last_frame_cannot_open(self):
        """首尾帧没有开单入口；绕过页面也凑不出合法三帧（重复 id / 非紧邻都被拒）。"""
        shot_id, _ = self.seed_shot(3)
        rows = frame_rows(self.client, shot_id)
        base = {
            "prev_id": str(rows[0]["id"]), "target_id": str(rows[1]["id"]),
            "next_id": str(rows[2]["id"]),
            "prev_sha": rows[0]["sha256"], "target_sha": rows[1]["sha256"],
            "next_sha": rows[2]["sha256"],
        }
        # 重复 id（想把首帧同时当 prev/target）→ 409 不建单
        invalid = dict(base)
        invalid["prev_id"] = invalid["target_id"]
        rv = self.client.post(f"/shots/{shot_id}/orders", data=invalid,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertFalse(rv.get_json()["created"])
        self.assertEqual(
            self.client.get(f"/shots/{shot_id}.json").get_json()["orders"], []
        )
        # 用不存在的帧号凑「首帧开单」→ 报已删除，不建单
        missing = dict(base)
        missing["prev_id"] = "9999"
        rv = self.client.post(f"/shots/{shot_id}/orders", data=missing,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertIn("删除", rv.get_json()["error"])
        self.assertEqual(
            self.client.get(f"/shots/{shot_id}.json").get_json()["orders"], []
        )

    def test_10b_open_order_missing_fields_rejected(self):
        shot_id, _ = self.seed_shot(3)
        rv = self.client.post(
            f"/shots/{shot_id}/orders", data={"target_id": "1"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(rv.status_code, 409)
        self.assertIn("不完整", rv.get_json()["error"])

    # ---------- 开单入口并发核对（本次修复重点） ----------

    def _trio_form(self, client, shot_id, target_index):
        """构造页面确认时会提交的三帧 id + 读图哈希。"""
        rows = frame_rows(client, shot_id)
        prev, target, nxt = rows[target_index - 1], rows[target_index], rows[target_index + 1]
        return {
            "prev_id": str(prev["id"]), "target_id": str(target["id"]),
            "next_id": str(nxt["id"]),
            "prev_sha": prev["sha256"], "target_sha": target["sha256"],
            "next_sha": nxt["sha256"],
        }

    def test_09c_front_insert_does_not_retarget_stale_page(self):
        """旧页按帧位选了第二帧；别窗在最前面插帧后，身份建单仍锁定摄影师看过的三帧。"""
        shot_id, images = self.seed_shot(5)
        # 摄影师页面停留在插帧前：记下当时第 1/2/3 帧（0 基 1/2/3）
        form = self._trio_form(self.client, shot_id, 2)
        intended_target_id = int(form["target_id"])
        intended_hashes = [form["prev_sha"], form["target_sha"], form["next_sha"]]
        # 另一窗口在最前面插一帧：旧的「第 2 帧」位置现在指向另一张图
        upload(self.client, f"/shots/{shot_id}/frames",
               make_png((1, 200, 90)), extra={"position": "0"})
        rows = frame_rows(self.client, shot_id)
        self.assertEqual(rows[3]["id"], intended_target_id)  # 目标整体后移到第 4 位
        # 用旧页确认的三帧身份开单：应成功，且留档的就是摄影师看过的三张图
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 200)
        order_id = rv.get_json()["order_id"]
        order = self.client.get(f"/orders/{order_id}.json").get_json()
        self.assertEqual([s["frame_id"] for s in order["snapshots"]],
                         [int(form["prev_id"]), intended_target_id, int(form["next_id"])])
        self.assertEqual([s["sha256"] for s in order["snapshots"]], intended_hashes)

    def test_09d_image_swap_before_confirm_rejected(self):
        """别窗交件把三帧之一换图后，旧页确认 → 哈希对不上，拒绝建单、不写任何单。"""
        shot_id, _ = self.seed_shot(5)
        # 摄影师旧页在换图前记下三帧 id 与当时看到的哈希
        stale_form = self._trio_form(self.client, shot_id, 2)
        target_id = int(stale_form["target_id"])
        # 另一窗口开单并交件，把同一目标帧换成新图（frame_id 不变、内容/sha 改变）
        open_order_for(self.client, shot_id, 2)
        replacement = make_png((70, 80, 90))
        upload(self.client, "/orders/1/submit", replacement)
        self.assertEqual(
            self.client.get("/orders/1.json").get_json()["status"], "matched"
        )
        rows = {r["id"]: r for r in frame_rows(self.client, shot_id)}
        self.assertNotEqual(rows[target_id]["sha256"], stale_form["target_sha"])
        before_orders = [o["id"] for o in
                         self.client.get(f"/shots/{shot_id}.json").get_json()["orders"]]
        # 摄影师用换图前的旧页确认开第二单
        rv = self.client.post(f"/shots/{shot_id}/orders", data=stale_form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertFalse(rv.get_json()["created"])
        self.assertIn("目标", rv.get_json()["error"])
        # 没有新增任何补拍单
        after_orders = [o["id"] for o in
                        self.client.get(f"/shots/{shot_id}.json").get_json()["orders"]]
        self.assertEqual(after_orders, before_orders)

    def test_09e_trio_frame_deleted_before_confirm_rejected(self):
        """等待确认期间三帧之一被删 → 提示重选，本次不建单。"""
        shot_id, _ = self.seed_shot(5)
        form = self._trio_form(self.client, shot_id, 2)
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[2]}/delete")  # 删掉目标帧
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertIn("目标一帧已从帧条删除", rv.get_json()["error"])
        self.assertEqual(
            self.client.get(f"/shots/{shot_id}.json").get_json()["orders"], []
        )

    def test_09f_trio_split_by_insert_before_confirm_rejected(self):
        """等待确认期间在三帧中间插帧 → 不再相邻，拒绝建单。"""
        shot_id, _ = self.seed_shot(5)
        form = self._trio_form(self.client, shot_id, 2)
        upload(self.client, f"/shots/{shot_id}/frames",
               make_png((8, 8, 8)), extra={"position": "2"})
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertIn("不相邻或次序改变", rv.get_json()["error"])
        self.assertEqual(
            self.client.get(f"/shots/{shot_id}.json").get_json()["orders"], []
        )

    def test_09g_trio_reordered_before_confirm_rejected(self):
        """等待确认期间三帧被调序拆散 → 拒绝建单。"""
        shot_id, _ = self.seed_shot(5)
        form = self._trio_form(self.client, shot_id, 2)
        ids = frame_ids(self.client, shot_id)
        moved = [ids[0], ids[2], ids[1], ids[3], ids[4]]  # 交换 prev/target
        self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(i)) for i in moved]),
        )
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 409)
        self.assertIn("次序", rv.get_json()["error"])

    def test_09h_elsewhere_change_trio_intact_still_opens(self):
        """镜头别处插帧/删帧/调序但三帧仍按原序紧邻且未换图 → 照常开单留档。"""
        shot_id, images = self.seed_shot(6)
        form = self._trio_form(self.client, shot_id, 2)
        # 末尾插帧
        upload(self.client, f"/shots/{shot_id}/frames", make_png((5, 5, 5)))
        # 删掉头帧（三帧整体前移，身份与相邻关系不变）
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[0]}/delete")
        # 把当前末帧挪到最前：三帧相对次序仍连续
        ids = frame_ids(self.client, shot_id)
        self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(ids[-1]))] +
                           [("order", str(i)) for i in ids[:-1]]),
        )
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        self.assertEqual(rv.status_code, 200)
        order = self.client.get(f"/orders/1.json").get_json()
        import hashlib
        self.assertEqual(
            [s["sha256"] for s in order["snapshots"]],
            [hashlib.sha256(images[i]).hexdigest() for i in (1, 2, 3)],
        )
        self.assertEqual(
            [s["frame_id"] for s in order["snapshots"]],
            [int(form["prev_id"]), int(form["target_id"]), int(form["next_id"])],
        )

    def test_09i_confirm_archives_three_viewed_blobs(self):
        """成功开单时留档的三张 BLOB 与摄影师核对的帧内容逐字节一致。"""
        shot_id, images = self.seed_shot(5)
        form = self._trio_form(self.client, shot_id, 2)
        rv = self.client.post(f"/shots/{shot_id}/orders", data=form,
                              headers={"Accept": "application/json"})
        order_id = rv.get_json()["order_id"]
        order = self.client.get(f"/orders/{order_id}.json").get_json()
        archived = [self.client.get(s["image_url"]).data for s in order["snapshots"]]
        self.assertEqual(archived, [images[1], images[2], images[3]])

    # ---------- 交件判定 ----------

    def test_11_happy_path_replace_target(self):
        shot_id, images = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        new_png = make_png((90, 90, 90))
        rv = upload(self.client, "/orders/1/submit", new_png,
                    extra=None)
        self.assertEqual(rv.status_code, 200)
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "matched")
        import hashlib
        hashes = frame_hashes(self.client, shot_id)
        self.assertEqual(hashes[2], hashlib.sha256(new_png).hexdigest())
        # 前后两帧原图不动
        self.assertEqual(hashes[1], hashlib.sha256(images[1]).hexdigest())
        self.assertEqual(hashes[3], hashlib.sha256(images[3]).hexdigest())
        # 新图可从单上取回
        rv = self.client.get("/orders/1/new-raw")
        self.assertEqual(rv.data, new_png)
        # 三张原图留档仍可核对
        for snap in order["snapshots"]:
            rv = self.client.get(snap["image_url"])
            self.assertEqual(rv.status_code, 200)
            self.assertTrue(rv.data.startswith(PNG_SIG))

    def test_12_elsewhere_edit_still_matches(self):
        """镜头别处改动（末位插帧、删头帧导致整体移位、调序）不影响替换。"""
        shot_id, images = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        # 末尾插一帧
        upload(self.client, f"/shots/{shot_id}/frames", make_png((5, 5, 5)))
        # 删掉首帧：三帧整体前移但仍相邻、仍是原图
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[0]}/delete")
        # 把最后一帧挪到最前：三帧相对次序与相邻关系不变
        ids = frame_ids(self.client, shot_id)
        self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict(
                [("order", str(ids[-1]))] + [("order", str(i)) for i in ids[:-1]]
            ),
        )
        new_png = make_png((7, 77, 177))
        rv = self.client.post("/orders/1/submit",
                              data={"image": (io.BytesIO(new_png), "n.png")},
                              content_type="multipart/form-data")
        self.assertEqual(rv.status_code, 302)
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "matched")

    def test_13_delete_one_of_trio_mismatch_keeps_strip(self):
        shot_id, images = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[1]}/delete")  # 删掉前一帧
        before = frame_hashes(self.client, shot_id)  # 删帧后的帧条即为“照旧”基准
        new_png = make_png((33, 66, 99))
        upload(self.client, "/orders/1/submit", new_png)
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")
        self.assertIn("前一帧已从帧条删除", order["detail"])
        # 帧条照旧
        self.assertEqual(frame_hashes(self.client, shot_id), before)
        # 新图留在单上
        self.assertEqual(self.client.get("/orders/1/new-raw").data, new_png)

    def test_14_insert_between_trio_mismatch(self):
        shot_id, _ = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        upload(self.client, f"/shots/{shot_id}/frames", make_png((8, 8, 8)),
               extra={"position": "2"})  # 插到目标帧前面，三帧不再相邻
        upload(self.client, "/orders/1/submit", make_png((9, 9, 9)))
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")
        self.assertIn("不相邻或次序改变", order["detail"])

    def test_15_reorder_trio_apart_mismatch(self):
        shot_id, _ = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        ids = frame_ids(self.client, shot_id)
        # 把前一帧与目标帧交换，三帧被拆散
        moved = [ids[0], ids[2], ids[1], ids[3], ids[4]]
        self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(i)) for i in moved]),
        )
        upload(self.client, "/orders/1/submit", make_png((1, 1, 1)))
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")

    def test_16_target_replaced_before_submit_mismatch(self):
        """开单后目标帧被剪辑员换成别的图：不再是开单原图 → 拒绝替换。"""
        shot_id, _ = self.seed_shot(5)
        ids = frame_ids(self.client, shot_id)
        open_order_for(self.client, shot_id, 2)
        # 删第 3 帧再在原位插回一张不同的图（frame_id 也变了）
        self.client.post(f"/frames/{ids[2]}/delete")
        upload(self.client, f"/shots/{shot_id}/frames", make_png((12, 34, 56)),
               extra={"position": "2"})
        before = frame_hashes(self.client, shot_id)
        upload(self.client, "/orders/1/submit", make_png((7, 7, 7)))
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")
        self.assertIn("目标", order["detail"])
        self.assertEqual(frame_hashes(self.client, shot_id), before)

    def test_17_only_first_valid_png_counts(self):
        shot_id, _ = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        # 先交无效文件：单仍 open，不消费
        rv = upload(self.client, "/orders/1/submit", b"bad")
        self.assertEqual(self.client.get("/orders/1.json").get_json()["status"], "open")
        # 超 2 MiB 的合法 PNG：路由层校验拒绝，单仍 open
        rv = upload(self.client, "/orders/1/submit",
                    make_png(pad=2 * 1024 * 1024))
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(self.client.get("/orders/1.json").get_json()["status"], "open")
        # 超过请求体硬上限（3 MiB）→ 框架 413，单仍 open
        rv = upload(self.client, "/orders/1/submit",
                    make_png(pad=3 * 1024 * 1024 + 1))
        self.assertEqual(rv.status_code, 413)
        self.assertEqual(self.client.get("/orders/1.json").get_json()["status"], "open")
        # 第一张有效 PNG：制造 mismatch 并定论
        ids = frame_ids(self.client, shot_id)
        self.client.post(f"/frames/{ids[1]}/delete")
        first = make_png((200, 10, 10))
        upload(self.client, "/orders/1/submit", first)
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")
        first_hash = order["new_sha256"]
        # 重送：照报原结果，新图不换
        second = make_png((10, 200, 10))
        rv = self.client.post("/orders/1/submit",
                              data={"image": (io.BytesIO(second), "again.png")},
                              content_type="multipart/form-data",
                              headers={"Accept": "application/json"})
        body = rv.get_json()
        self.assertTrue(body["replayed"])
        self.assertEqual(body["status"], "mismatch")
        order = self.client.get("/orders/1.json").get_json()
        self.assertEqual(order["new_sha256"], first_hash)
        self.assertEqual(self.client.get("/orders/1/new-raw").data, first)

    def test_18_json_submit_returns_verdict(self):
        shot_id, _ = self.seed_shot(3)
        open_order_for(self.client, shot_id, 1)
        rv = self.client.post("/orders/1/submit",
                              data={"image": (io.BytesIO(make_png((1, 2, 3))), "n.png")},
                              content_type="multipart/form-data",
                              headers={"Accept": "application/json"})
        body = rv.get_json()
        self.assertEqual(body["status"], "matched")
        self.assertFalse(body["replayed"])

    def test_19_persistence_after_restart(self):
        """重启（重新 create_app 指向同一 db 文件）后原图、新图、结论都在。"""
        shot_id, images = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        # 先拆散三帧再交件 → mismatch 留档
        ids = frame_ids(self.client, shot_id)
        moved = [ids[0], ids[2], ids[1], ids[3], ids[4]]
        self.client.post(
            f"/shots/{shot_id}/reorder",
            data=MultiDict([("order", str(i)) for i in moved]),
        )
        new_png = make_png((50, 60, 70))
        upload(self.client, "/orders/1/submit", new_png)
        snap_urls = [s["image_url"] for s in
                     self.client.get("/orders/1.json").get_json()["snapshots"]]
        snap_before = [self.client.get(u).data for u in snap_urls]

        # 模拟重启
        app2 = create_app({"TESTING": True, "DB_PATH": self.db_path})
        client2 = app2.test_client()
        order = client2.get("/orders/1.json").get_json()
        self.assertEqual(order["status"], "mismatch")
        self.assertEqual(order["detail"] is not None, True)
        self.assertEqual(client2.get("/orders/1/new-raw").data, new_png)
        snap_after = [client2.get(s["image_url"]).data for s in order["snapshots"]]
        self.assertEqual(snap_after, snap_before)
        ids_before = frame_ids(self.client, shot_id)
        self.assertEqual(
            [client2.get(f"/frames/{i}/raw").data for i in frame_ids(client2, shot_id)],
            [self.client.get(f"/frames/{i}/raw").data for i in ids_before],
        )

    def test_20_concurrent_submit_decides_once(self):
        """并发交件：只有第一张有效 PNG 定论，另一张被幂等挡回。"""
        import threading
        shot_id, _ = self.seed_shot(5)
        open_order_for(self.client, shot_id, 2)
        results = []

        def deliver(color):
            client = self.app.test_client()
            rv = client.post(
                "/orders/1/submit",
                data={"image": (io.BytesIO(make_png(color)), "c.png")},
                content_type="multipart/form-data",
                headers={"Accept": "application/json"},
            )
            results.append(rv.get_json())

        t1 = threading.Thread(target=deliver, args=((11, 22, 33),))
        t2 = threading.Thread(target=deliver, args=((44, 55, 66),))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        statuses = sorted(r["status"] for r in results)
        self.assertEqual(statuses, ["matched", "matched"])
        self.assertEqual(len({r["new_sha256"] for r in results}), 1)
        replayed = [r for r in results if r["replayed"]]
        self.assertEqual(len(replayed), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
