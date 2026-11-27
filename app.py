"""テスト前しつもん箱 - 定期テスト前に科目・範囲ごとに質問し合える掲示板

接続文字列は環境変数 AZURE_STORAGE_CONNECTION_STRING から読み込みます。
（コードやリポジトリには絶対に書かないこと）
環境変数がない場合は、メモリ上に保存する「お試しモード」で動きます。
"""
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone

from flask import (Flask, Response, abort, redirect, render_template, request,
                   session, url_for)

# ---------------- 設定 ----------------
SUBJECTS = ["国語", "数学", "英語", "理科", "社会", "情報", "その他"]
TEST_NAME = os.environ.get("TEST_NAME", "期末テスト")
TEST_DATE = os.environ.get("TEST_DATE", "2026-12-08")  # テスト初日（YYYY-MM-DD）
ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
JST = timezone(timedelta(hours=9))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 画像は5MBまで
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24))


def now_str():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


def new_id(newest_first=True):
    """RowKey 用のID。新しい順に並ぶよう、時刻を逆にした数字を先頭につける"""
    ms = int(time.time() * 1000)
    if newest_first:
        ms = 10**13 - ms
    return f"{ms:013d}-{uuid.uuid4().hex[:6]}"


# ---------------- 保存先（Azure / お試し） ----------------
class AzureStore:
    """投稿は Table Storage、画像は Blob Storage に保存する"""

    def __init__(self, conn_str):
        from azure.core.exceptions import ResourceExistsError
        from azure.data.tables import TableServiceClient
        from azure.storage.blob import BlobServiceClient

        tables = TableServiceClient.from_connection_string(conn_str)
        self.questions = tables.create_table_if_not_exists("questions")
        self.answers = tables.create_table_if_not_exists("answers")
        blobs = BlobServiceClient.from_connection_string(conn_str)
        self.images = blobs.get_container_client("images")
        try:
            self.images.create_container()  # 非公開コンテナ。画像はアプリ経由で表示する
        except ResourceExistsError:
            pass

    def list_questions(self):
        return [dict(e) for e in self.questions.query_entities("PartitionKey eq 'q'")]

    def get_question(self, qid):
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return dict(self.questions.get_entity("q", qid))
        except ResourceNotFoundError:
            return None

    def add_question(self, q):
        self.questions.create_entity(q)

    def update_question(self, q):
        from azure.data.tables import UpdateMode
        self.questions.update_entity(q, mode=UpdateMode.MERGE)

    def list_answers(self, qid):
        return [dict(e) for e in self.answers.query_entities(
            "PartitionKey eq @qid", parameters={"qid": qid})]

    def add_answer(self, a):
        self.answers.create_entity(a)

    def save_image(self, name, data, content_type):
        from azure.storage.blob import ContentSettings
        self.images.upload_blob(name, data, overwrite=True,
                                content_settings=ContentSettings(content_type=content_type))

    def get_image(self, name):
        from azure.core.exceptions import ResourceNotFoundError
        try:
            blob = self.images.download_blob(name)
            return blob.readall(), blob.properties.content_settings.content_type
        except ResourceNotFoundError:
            return None


class MemoryStore:
    """接続文字列がないときのお試し用（再起動すると消える）"""

    def __init__(self):
        self.q, self.a, self.img = {}, {}, {}

    def list_questions(self):
        return [dict(v) for v in self.q.values()]

    def get_question(self, qid):
        return dict(self.q[qid]) if qid in self.q else None

    def add_question(self, q):
        self.q[q["RowKey"]] = dict(q)

    def update_question(self, q):
        self.q[q["RowKey"]].update(q)

    def list_answers(self, qid):
        return [dict(v) for v in self.a.values() if v["PartitionKey"] == qid]

    def add_answer(self, a):
        self.a[a["PartitionKey"] + a["RowKey"]] = dict(a)

    def save_image(self, name, data, content_type):
        self.img[name] = (data, content_type)

    def get_image(self, name):
        return self.img.get(name)


_conn = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
store = AzureStore(_conn) if _conn else MemoryStore()
DEMO_MODE = not _conn


# ---------------- 共通処理 ----------------
def days_until_test():
    try:
        return (date.fromisoformat(TEST_DATE) - datetime.now(JST).date()).days
    except ValueError:
        return None


@app.context_processor
def inject_common():
    return {"subjects": SUBJECTS, "test_name": TEST_NAME,
            "days_left": days_until_test(), "demo_mode": DEMO_MODE}


def save_uploaded_image(file):
    """画像があれば Blob に保存してファイル名を返す。なければ空文字"""
    if not file or not file.filename:
        return ""
    if file.mimetype not in ALLOWED_IMAGE_TYPES:
        return None
    ext = file.mimetype.split("/")[1].replace("jpeg", "jpg")
    name = f"{uuid.uuid4().hex}.{ext}"
    store.save_image(name, file.read(), file.mimetype)
    return name


def clean(text, limit):
    return (text or "").strip()[:limit]


# ---------------- ページ ----------------
@app.route("/")
def index():
    subject = request.args.get("subject", "")
    sort = request.args.get("sort", "new")
    only_open = request.args.get("open") == "1"
    keyword = request.args.get("q", "").strip()

    qs = store.list_questions()
    if subject:
        qs = [q for q in qs if q.get("subject") == subject]
    if only_open:
        qs = [q for q in qs if not q.get("solved")]
    if keyword:
        qs = [q for q in qs if keyword in q.get("title", "") + q.get("scope", "") + q.get("body", "")]

    qs.sort(key=lambda q: q["RowKey"])  # 新しい順
    if sort == "metoo":
        qs.sort(key=lambda q: q.get("metoo", 0), reverse=True)
    elif sort == "noanswer":
        qs.sort(key=lambda q: q.get("answer_count", 0))

    counts = {s: 0 for s in SUBJECTS}
    for q in store.list_questions():
        if not q.get("solved") and q.get("subject") in counts:
            counts[q["subject"]] += 1

    return render_template("index.html", questions=qs, subject=subject, sort=sort,
                           only_open=only_open, keyword=keyword, open_counts=counts)


@app.route("/new", methods=["GET", "POST"])
def new_question():
    error = None
    form = request.form
    if request.method == "POST":
        subject = form.get("subject")
        title = clean(form.get("title"), 60)
        body = clean(form.get("body"), 1000)
        if subject not in SUBJECTS or not title or not body:
            error = "科目・タイトル・質問内容は必ず入力してください。"
        else:
            image = save_uploaded_image(request.files.get("image"))
            if image is None:
                error = "画像は PNG / JPEG / GIF / WebP のみ投稿できます。"
            else:
                qid = new_id()
                store.add_question({
                    "PartitionKey": "q", "RowKey": qid,
                    "subject": subject, "scope": clean(form.get("scope"), 40),
                    "title": title, "body": body,
                    "nickname": clean(form.get("nickname"), 20) or "名無しの受験生",
                    "image": image, "metoo": 0, "answer_count": 0,
                    "solved": False, "created": now_str(),
                })
                return redirect(url_for("detail", qid=qid))
    return render_template("new.html", error=error, form=form,
                           preset=request.args.get("subject", ""))


@app.route("/q/<qid>")
def detail(qid):
    q = store.get_question(qid)
    if not q:
        abort(404)
    answers = sorted(store.list_answers(qid), key=lambda a: a["RowKey"])
    pressed = qid in session.get("metoo", [])
    return render_template("detail.html", q=q, answers=answers, pressed=pressed,
                           error=request.args.get("error"))


@app.route("/q/<qid>/answer", methods=["POST"])
def answer(qid):
    q = store.get_question(qid)
    if not q:
        abort(404)
    body = clean(request.form.get("body"), 1000)
    if not body:
        return redirect(url_for("detail", qid=qid, error="回答を入力してください。") + "#answer-form")
    image = save_uploaded_image(request.files.get("image"))
    if image is None:
        return redirect(url_for("detail", qid=qid, error="画像は PNG / JPEG / GIF / WebP のみです。") + "#answer-form")
    store.add_answer({
        "PartitionKey": qid, "RowKey": new_id(newest_first=False),
        "body": body, "image": image,
        "nickname": clean(request.form.get("nickname"), 20) or "名無しの受験生",
        "created": now_str(),
    })
    store.update_question({"PartitionKey": "q", "RowKey": qid,
                           "answer_count": q.get("answer_count", 0) + 1})
    return redirect(url_for("detail", qid=qid) + "#answers")


@app.route("/q/<qid>/metoo", methods=["POST"])
def metoo(qid):
    q = store.get_question(qid)
    if not q:
        abort(404)
    pressed = session.get("metoo", [])
    if qid not in pressed:  # 同じ人が何度も押せないようにする
        store.update_question({"PartitionKey": "q", "RowKey": qid,
                               "metoo": q.get("metoo", 0) + 1})
        session["metoo"] = pressed + [qid]
    return redirect(request.referrer or url_for("detail", qid=qid))


@app.route("/q/<qid>/solve", methods=["POST"])
def solve(qid):
    q = store.get_question(qid)
    if not q:
        abort(404)
    store.update_question({"PartitionKey": "q", "RowKey": qid, "solved": True})
    return redirect(url_for("detail", qid=qid))


@app.route("/images/<name>")
def image(name):
    result = store.get_image(name)
    if not result:
        abort(404)
    data, content_type = result
    return Response(data, mimetype=content_type,
                    headers={"Cache-Control": "public, max-age=86400"})


@app.errorhandler(413)
def too_large(_):
    return render_template("message.html", message="画像が大きすぎます（5MBまで）。"), 413


@app.errorhandler(404)
def not_found(_):
    return render_template("message.html", message="ページが見つかりませんでした。"), 404


if __name__ == "__main__":
    app.run(debug=True)
