"""File manager routes (/apps/{id}/files): reads at once, every change an app_files job."""

import io
import zipfile
from typing import Any

from helpers import API, admin, code, deploy_nginx, spy_events, volumes_of, wait_job, zip_bytes


def _app(client: Any) -> str:
    admin(client)
    deployed = deploy_nginx(client, "Vitrine", 8190)
    assert wait_job(client, deployed.json()["job"]["id"])["status"] == "succeeded"
    return f"{API}/apps/{deployed.json()['app']['id']}/files"


def _done(client: Any, r: Any) -> dict[str, Any]:
    assert r.status_code == 202, r.text
    assert r.json()["kind"] == "app_files"
    return wait_job(client, r.json()["id"])


def test_browse_upload_edit_move_remove_and_download(client: Any) -> None:
    url = _app(client)
    root = volumes_of(client)
    names = [e["name"] for e in client.get(url).json()["entries"]]
    assert names == ["conf", "html", "sites"]
    events, undo = spy_events(client)

    jar = zip_bytes(("fabric.mod.json", "{}"))
    up = client.post(f"{url}/upload", params={"folder": "html", "name": "a.jar"}, content=jar)
    assert _done(client, up)["status"] == "succeeded"
    assert (root / "html/a.jar").read_bytes() == jar
    again = client.post(f"{url}/upload", params={"folder": "html", "name": "a.jar"}, content=b"x")
    assert again.status_code == 409 and code(again) == "file_exists"
    broken = client.post(f"{url}/upload", params={"folder": "html", "name": "a.jar",
                                                   "overwrite": "true"}, content=b"x")  # fmt: skip
    failed = _done(client, broken)
    assert failed["status"] == "failed" and (root / "html/a.jar").read_bytes() == jar
    assert not [p for p in root.iterdir() if p.name.startswith(".hivora-")]

    new = client.put(f"{url}/content", json={"path": "html/notes.txt", "content": "un\n"})
    assert _done(client, new)["status"] == "succeeded"
    read = client.get(f"{url}/content", params={"path": "html/notes.txt"}).json()
    saved = client.put(f"{url}/content", json={"path": "html/notes.txt", "content": "deux\n",
                                               "base_sha256": read["sha256"]})  # fmt: skip
    assert _done(client, saved)["status"] == "succeeded"
    assert (root / "html/notes.txt").read_text() == "deux\n"
    stale = client.put(f"{url}/content", json={"path": "html/notes.txt", "content": "x",
                                               "base_sha256": read["sha256"]})  # fmt: skip
    assert stale.status_code == 409 and code(stale) == "file_changed"

    assert (
        _done(client, client.post(f"{url}/folder", json={"path": "html/docs"}))["status"]
        == "succeeded"
    )
    moved = client.post(f"{url}/move", json={"path": "html/notes.txt", "to": "html/docs/n.txt"})
    assert _done(client, moved)["status"] == "succeeded"
    folder = client.get(f"{url}/download", params={"path": "html/docs"})
    assert zipfile.ZipFile(io.BytesIO(folder.content)).namelist() == ["docs/n.txt"]
    file = client.get(f"{url}/download", params={"path": "html/docs/n.txt"})
    assert file.content == b"deux\n" and "attachment" in file.headers["content-disposition"]

    assert _done(client, client.delete(url, params={"path": "html/docs"}))["status"] == "succeeded"
    assert not (root / "html/docs").exists()
    undo()
    changes = [(p["op"], p["path"]) for t, p in events if t == "app.file_changed"]
    assert changes == [("upload", "html/a.jar"), ("write", "html/notes.txt"),
                       ("write", "html/notes.txt"), ("mkdir", "html/docs"),
                       ("move", "html/notes.txt"), ("delete", "html/docs")]  # fmt: skip


def test_refusals(client: Any) -> None:
    url = _app(client)
    cases = [
        client.delete(url, params={"path": "html"}),
        client.post(f"{url}/move", json={"path": "conf", "to": "conf2"}),
        client.get(url, params={"path": "../.."}),
        client.get(f"{url}/content", params={"path": "html/missing.txt"}),
        client.get(f"{API}/apps/9999/files"),
    ]
    assert [(r.status_code, code(r)) for r in cases] == [
        (403, "protected_path"), (403, "protected_path"), (422, "invalid_path"),
        (404, "app_file_not_found"), (404, "app_not_found"),
    ]  # fmt: skip


def _stage(client: Any, name: str, body: bytes) -> Any:
    return client.post(f"{API}/apps/uploads", params={"name": name}, content=body)


def test_mods_sent_with_the_form_are_in_place_before_the_first_start(client: Any) -> None:
    admin(client)
    detail = client.get(f"{API}/templates/minecraft").json()
    first = detail["uploads"][0]
    assert (first["when"], first["path"], first["loader"]) == (
        {"server_type": "FABRIC"},
        "mods",
        "fabric",
    )
    fabric = _stage(client, "sodium.jar", zip_bytes(("fabric.mod.json", "{}")))
    forge = _stage(client, "jei.jar", zip_bytes(("META-INF/mods.toml", "")))
    assert fabric.status_code == 201, fabric.text
    assert (fabric.json()["loader"], forge.json()["loader"]) == ("fabric", "forge")
    assert _stage(client, "x/y.jar", b"x").status_code == 422

    inputs: dict[str, Any] = {"eula": True, "version": "1.21.1", "server_type": "FABRIC"}
    body: dict[str, Any] = {"template": "minecraft", "name": "Cube", "inputs": inputs}
    refused = [
        client.post(f"{API}/apps", json={**body, "uploads": [
            {"token": forge.json()["token"], "name": "jei.jar"}]}),  # a Forge mod on Fabric
        client.post(f"{API}/apps", json={**body, "inputs": {**inputs, "server_type": "VANILLA"},
                                         "uploads": [{"token": fabric.json()["token"],
                                                      "name": "sodium.jar"}]}),
        client.post(f"{API}/apps", json={**body, "uploads": [
            {"token": "0" * 32, "name": "gone.jar"}]}),
    ]  # fmt: skip
    assert [code(r) for r in refused] == ["wrong_loader", "upload_not_accepted",
                                          "app_file_not_found"]  # fmt: skip
    assert client.get(f"{API}/apps").json() == []  # nothing created

    ok = client.post(f"{API}/apps", json={**body, "uploads": [
        {"token": fabric.json()["token"], "name": "sodium.jar"}]})  # fmt: skip
    assert ok.status_code == 202, ok.text
    job = wait_job(client, ok.json()["job"]["id"])
    assert job["status"] == "succeeded"
    mod = volumes_of(client, ok.json()["app"]["slug"]) / "data/mods/sodium.jar"
    assert zipfile.is_zipfile(mod)
    assert (
        "placed 1 file(s) sent with the form: data/mods/sodium.jar"
        in client.get(f"{API}/jobs/{job['id']}").json()["log"]
    )
