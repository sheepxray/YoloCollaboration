"""远程训练数据集上传兼容标注站标注包（无 data.yaml）回归。"""
import io
import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import create_app  # noqa: E402

ADMIN_PW = "Remote-annotation-admin-71"


def make_annotation_zip() -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README.txt", "YoloTrain annotation export")
        zf.writestr("classes.json", json.dumps({"classes": ["cat", "dog"]}))
        zf.writestr("classes.txt", "cat\ndog\n")
        zf.writestr("images/a.jpg", b"image-a")
        zf.writestr("images/b.jpg", b"image-b")
        zf.writestr("labels/a.txt", "0 0.5 0.5 0.2 0.2\n")
        zf.writestr("labels/b.txt", "1 0.5 0.5 0.2 0.2\n")
    buf.seek(0)
    return buf


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


with tempfile.TemporaryDirectory(prefix="yolo-remote-annotation-test-") as td:
    server = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="a" * 32)
    server.config["TESTING"] = True
    admin = server.test_client()
    csrf = login(admin)

    # 1) YoloTrain 标注包：无 data.yaml 也应通过校验并入队，由 worker 自动切分。
    response = admin.post(
        "/api/admin/remote/jobs",
        data={
            "params": json.dumps({"epochs": 1, "dataset_source": "upload"}),
            "dataset": (make_annotation_zip(), "yolo_annotations_20261230_test.zip"),
        },
        content_type="multipart/form-data",
        headers=csrf,
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    job = response.get_json()["job"]
    assert job["dataset_name"] == "yolo_annotations_20261230_test.zip"
    assert job["params"]["dataset_source"] == "upload"
    stored = Path(td) / "remote" / "datasets" / (job["id"] + ".zip")
    assert stored.is_file()
    data = stored.read_bytes()
    assert len(data) == job["dataset_size"]
    assert hashlib.sha256(data).hexdigest() == job["dataset_sha256"]
    with zipfile.ZipFile(stored) as zf:
        stored_names = set(zf.namelist())
        assert "data.yaml" in stored_names
        yaml_text = zf.read("data.yaml").decode("utf-8")
        assert "train: images/train" in yaml_text and "val: images/val" in yaml_text
        train_images = [n for n in stored_names if n.startswith("images/train/")]
        val_images = [n for n in stored_names if n.startswith("images/val/")]
        assert len(train_images) == 1 and len(val_images) == 1
        for image_name in train_images + val_images:
            split = image_name.split("/")[1]
            stem = Path(image_name).stem
            assert f"labels/{split}/{stem}.txt" in stored_names
        assert "classes.json" in stored_names and "README.txt" in stored_names

    # 2) 缺少 images/ 或 labels/ 的包仍需拒绝。
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README.txt", "only readme")
    buf.seek(0)
    response = admin.post(
        "/api/admin/remote/jobs",
        data={"params": json.dumps({"epochs": 1}), "dataset": (buf, "bad.zip")},
        content_type="multipart/form-data",
        headers=csrf,
    )
    assert response.status_code == 400, response.get_data(as_text=True)
    assert "images/ 或 labels/ 目录" in response.get_json()["error"]

print("test_remote_dataset_package: OK")
