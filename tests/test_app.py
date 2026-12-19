from __future__ import annotations

import asyncio
import gzip
import hashlib
import inspect
import io
import multiprocessing
import os
import re
import shutil
import subprocess
import threading
import uuid
import zipfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from urllib.parse import quote

import httpx
import pytest
from fastapi.responses import PlainTextResponse

from termroom.app import MAX_INLINE_IMAGE_BYTES, PACKAGE_ROOT, create_app
from termroom.assets import TERMINAL_FONT_ASSETS, static_asset_version
from termroom.config import Settings
from termroom.files import FileEntry, RecentFiles
from termroom.i18n import messages
from termroom.pwa_icon import PWA_ICON_VERSION
from termroom.ssh_backend import SSHBackendError

_TERMINAL_ACTIVITY_EPOCH_SECONDS = 1_700_000_000


def _terminal_activity_seconds(offset: int) -> int:
    return _TERMINAL_ACTIVITY_EPOCH_SECONDS + offset


def _static_asset_hash(filename: str) -> str:
    return hashlib.sha256((PACKAGE_ROOT / "static" / filename).read_bytes()).hexdigest()


def _terminal_activity_provider_helpers(app):
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None)
        == "/api/workspaces/{workspace_id}/terminal-activity"
    )
    scope = inspect.getclosurevars(endpoint).nonlocals[
        "refresh_terminal_activity_scope"
    ]
    refresh = inspect.getclosurevars(scope).nonlocals[
        "refresh_terminal_activity_provider"
    ]
    helpers = inspect.getclosurevars(refresh).nonlocals
    return refresh, helpers["terminal_activity_refreshes"]


def _probe_terminal_activity_cleanup_race(report, work_dir: str) -> None:
    async def run() -> None:
        root = Path(work_dir) / "root"
        root.mkdir()
        app = create_app(
            Settings.create(root, state_dir=Path(work_dir) / "state", access_token="test")
        )
        refresh, registry = _terminal_activity_provider_helpers(app)
        key = ("remote", "cleanup-probe")
        calls: list[list[str]] = []
        held: list[tuple[asyncio.Task[None], object]] = []

        async def provider(workspaces: list[dict[str, str]]) -> None:
            calls.append([workspace["id"] for workspace in workspaces])

        app.state.remote.refresh_terminal_activity = provider
        loop = asyncio.get_running_loop()

        class DelayedCleanupTask(asyncio.Task[None]):
            def add_done_callback(self, callback, *, context=None) -> None:
                if getattr(callback, "__name__", "") == "clear":
                    held.append((self, callback))
                else:
                    super().add_done_callback(callback, context=context)

        loop.set_task_factory(
            lambda loop, coroutine, context=None: DelayedCleanupTask(
                coroutine, loop=loop, context=context
            )
        )
        try:
            await refresh(key, [{"id": "A"}])
            assert key not in registry and len(held) == 1
            report.send({"stage": "A complete; cleanup held", "calls": calls.copy()})

            progress = asyncio.Event()

            async def request_b() -> None:
                report.send({"stage": "B helper entered", "calls": calls.copy()})
                await refresh(key, [{"id": "B"}])

            second = asyncio.create_task(request_b())
            loop.call_soon(
                lambda: (progress.set(), report.send({"stage": "same-loop sentinel"}))
            )
            await second
            assert progress.is_set()
            report.send({"stage": "B complete", "calls": calls, "progress": True})
        finally:
            loop.set_task_factory(None)

    asyncio.run(run())


def test_terminal_activity_provider_retires_completed_entry(tmp_path: Path) -> None:
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_probe_terminal_activity_cleanup_race,
        args=(sender, str(tmp_path)),
    )
    process.start()
    sender.close()
    process.join(timeout=2)
    timed_out = process.is_alive()
    if timed_out:
        process.terminate()
        process.join(timeout=1)
    reports = []
    while receiver.poll():
        try:
            reports.append(receiver.recv())
        except EOFError:
            break
    receiver.close()
    process.close()

    assert not timed_out, f"bounded child timed out: {reports!r}"
    assert reports[-1] == {
        "stage": "B complete",
        "calls": [["A"], ["B"]],
        "progress": True,
    }


@pytest.mark.asyncio
async def test_terminal_activity_provider_coalesces_and_refreshes_only_uncovered(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(
        Settings.create(root, state_dir=tmp_path / "state", access_token="test")
    )
    refresh, _ = _terminal_activity_provider_helpers(app)
    key = ("remote", "coalescing-probe")
    (root / "a").mkdir()
    (root / "b").mkdir()
    first_workspace = app.state.workspaces.open("a")
    second_workspace = app.state.workspaces.open("b")
    first_id = str(first_workspace["id"])
    second_id = str(second_workspace["id"])
    app.state.store.create_terminal(first_id, "first", "@1")
    app.state.store.create_terminal(second_id, "second", "@2")
    calls: list[list[str]] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    uncovered_started = asyncio.Event()

    async def provider(workspaces: list[dict[str, str]]) -> None:
        workspace_ids = [workspace["id"] for workspace in workspaces]
        calls.append(workspace_ids)
        if workspace_ids == [first_id]:
            first_started.set()
            await release_first.wait()
        elif workspace_ids == [second_id]:
            uncovered_started.set()
        for workspace_id in workspace_ids:
            app.state.store.observe_terminal_activity(
                workspace_id,
                [
                    {
                        "tmux_window": "@1" if workspace_id == first_id else "@2",
                        "activity_at": _terminal_activity_seconds(50),
                    }
                ],
            )

    app.state.remote.refresh_terminal_activity = provider

    async def request(
        workspace_ids: list[str], entered: asyncio.Event
    ) -> dict[str, object]:
        entered.set()
        await refresh(key, [{"id": workspace_id} for workspace_id in workspace_ids])
        return app.state.store.terminal_activity_summary(workspace_ids=workspace_ids)

    owner = asyncio.create_task(request([first_id], asyncio.Event()))
    await first_started.wait()
    covered_entered = asyncio.Event()
    overlap_entered = asyncio.Event()
    covered = asyncio.create_task(request([first_id], covered_entered))
    overlap = asyncio.create_task(request([first_id, second_id], overlap_entered))
    await covered_entered.wait()
    await overlap_entered.wait()

    release_first.set()
    owner_result, covered_result, overlap_result = await asyncio.wait_for(
        asyncio.gather(owner, covered, overlap), timeout=2
    )

    assert uncovered_started.is_set()
    assert calls == [[first_id], [second_id]]
    assert owner_result == covered_result
    assert {
        workspace["workspace_id"] for workspace in overlap_result["workspaces"]
    } == {first_id, second_id}


@pytest.mark.asyncio
async def test_terminal_activity_provider_preserves_newer_entry_on_both_cleanups(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(
        Settings.create(root, state_dir=tmp_path / "state", access_token="test")
    )
    refresh, registry = _terminal_activity_provider_helpers(app)
    key = ("remote", "identity-probe")
    calls: list[list[str]] = []
    first_started = asyncio.Event()
    newer_started = asyncio.Event()
    release_first = asyncio.Event()
    release_newer = asyncio.Event()
    held: list[tuple[asyncio.Task[None], object]] = []

    async def provider(workspaces: list[dict[str, str]]) -> None:
        workspace_ids = [workspace["id"] for workspace in workspaces]
        calls.append(workspace_ids)
        if workspace_ids == ["A"]:
            first_started.set()
            await release_first.wait()
        elif workspace_ids == ["C"]:
            newer_started.set()
            await release_newer.wait()

    app.state.remote.refresh_terminal_activity = provider
    loop = asyncio.get_running_loop()

    class DelayedCleanupTask(asyncio.Task[None]):
        def add_done_callback(self, callback, *, context=None) -> None:
            if getattr(callback, "__name__", "") == "clear":
                held.append((self, callback))
            else:
                super().add_done_callback(callback, context=context)

    loop.set_task_factory(
        lambda loop, coroutine, context=None: DelayedCleanupTask(
            coroutine, loop=loop, context=context
        )
    )
    try:
        first_caller = asyncio.create_task(refresh(key, [{"id": "A"}]))
        await first_started.wait()
        first_task = registry[key][1]
        first_clear = next(callback for task, callback in held if task is first_task)

        registry.pop(key)
        newer_caller = asyncio.create_task(refresh(key, [{"id": "C"}]))
        await newer_started.wait()
        newer_task = registry[key][1]
        newer_clear = next(callback for task, callback in held if task is newer_task)

        release_first.set()
        await first_caller
        assert registry[key][1] is newer_task
        first_clear(first_task)
        assert registry[key][1] is newer_task

        release_newer.set()
        await newer_caller
        assert key not in registry
        newer_clear(newer_task)
        assert key not in registry
        assert calls == [["A"], ["C"]]
    finally:
        release_first.set()
        release_newer.set()
        loop.set_task_factory(None)


@pytest.mark.asyncio
async def test_terminal_activity_provider_shield_and_failure_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(
        Settings.create(root, state_dir=tmp_path / "state", access_token="test")
    )
    refresh, registry = _terminal_activity_provider_helpers(app)
    key = ("remote", "cancellation-probe")
    started = asyncio.Event()
    release = asyncio.Event()
    newer_started = asyncio.Event()
    release_newer = asyncio.Event()
    calls: list[list[str]] = []

    async def provider(workspaces: list[dict[str, str]]) -> None:
        workspace_ids = [workspace["id"] for workspace in workspaces]
        calls.append(workspace_ids)
        if workspace_ids == ["A"]:
            started.set()
            await release.wait()
        elif workspace_ids == ["C"]:
            newer_started.set()
            await release_newer.wait()
        else:
            raise RuntimeError("provider unavailable")

    app.state.remote.refresh_terminal_activity = provider
    owner = asyncio.create_task(refresh(key, [{"id": "A"}]))
    await started.wait()
    first_task = registry[key][1]
    waiter_entered = asyncio.Event()

    async def wait_for_a() -> None:
        waiter_entered.set()
        await refresh(key, [{"id": "A"}])

    waiter = asyncio.create_task(wait_for_a())
    await waiter_entered.wait()
    registry.pop(key)
    newer = asyncio.create_task(refresh(key, [{"id": "C"}]))
    await newer_started.wait()
    newer_task = registry[key][1]
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert registry[key][1] is newer_task
    assert not first_task.cancelled() and not first_task.done()

    release.set()
    await owner
    assert registry[key][1] is newer_task
    release_newer.set()
    await newer
    await refresh(key, [{"id": "failed"}])

    assert key not in registry
    assert calls == [["A"], ["C"], ["failed"]]


@pytest.mark.asyncio
async def test_terminal_activity_summary_refreshes_two_remote_workspaces(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root, state_dir=tmp_path / "state", access_token="test-token"
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Activity QA",
        ssh_alias="",
        host="activity.example.test",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="existing_key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    first = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/first", "first"
    )
    second = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/second", "second"
    )
    first_terminal = app.state.store.create_terminal(str(first["id"]), "first", "@1")
    second_terminal = app.state.store.create_terminal(
        str(second["id"]), "second", "@2"
    )
    calls: list[list[str]] = []
    fail = False

    async def provider(workspaces: list[dict[str, str]]) -> None:
        workspace_ids = [str(workspace["id"]) for workspace in workspaces]
        calls.append(workspace_ids)
        if fail:
            raise RuntimeError("provider unavailable")
        for workspace in workspaces:
            window = "@1" if workspace["id"] == first["id"] else "@2"
            app.state.store.observe_terminal_activity(
                str(workspace["id"]),
                [{"tmux_window": window, "activity_at": _terminal_activity_seconds(50)}],
            )

    app.state.remote.refresh_terminal_activity = provider
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    params = [
        ("workspace_id", str(first["id"])),
        ("workspace_id", str(second["id"])),
    ]
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        response = await asyncio.wait_for(
            client.get("/api/terminal-activity/summary", params=params), timeout=2
        )
        fail = True
        fallback = await client.get("/api/terminal-activity/summary", params=params)

    assert response.status_code == 200
    assert fallback.status_code == 200
    assert fallback.json() == response.json()
    assert calls == [
        [str(first["id"]), str(second["id"])],
        [str(first["id"]), str(second["id"])],
    ]
    payload = response.json()
    assert set(payload) == {
        "ok",
        "terminals",
        "workspaces",
        "unread_count",
        "latest_unread_terminal_id",
    }
    assert payload["ok"] is True
    assert payload["unread_count"] == 0
    assert payload["latest_unread_terminal_id"] is None
    assert {
        terminal["workspace_id"] for terminal in payload["terminals"]
    } == {str(first["id"]), str(second["id"])}
    assert {
        terminal["terminal_id"] for terminal in payload["terminals"]
    } == {str(first_terminal["id"]), str(second_terminal["id"])}
    assert all(
        terminal["activity_at"] == _terminal_activity_seconds(50)
        and terminal["acknowledged_activity_at"] == _terminal_activity_seconds(50)
        and terminal["unread"] is False
        for terminal in payload["terminals"]
    )
    assert {
        workspace["workspace_id"] for workspace in payload["workspaces"]
    } == {str(first["id"]), str(second["id"])}
    assert all(
        workspace["terminal_count"] == 1
        and workspace["unread_terminal_count"] == 0
        and workspace["unread_count"] == 0
        and workspace["latest_unread_terminal_id"] is None
        for workspace in payload["workspaces"]
    )


async def _login(client: httpx.AsyncClient, password: str = "test-token") -> None:
    client.cookies.set("termroom_locale", "ko")
    response = await client.post(
        "/login",
        data={"password": password},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.cookies.get("termroom_session")


@pytest.mark.asyncio
async def test_authentication_and_home(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        unauthorized = await client.get("/", follow_redirects=False)
        assert unauthorized.status_code == 401

        await _login(client)
        authenticated = await client.get("/")
        assert authenticated.status_code == 200
        assert "Termroom" in authenticated.text
        assert "로컬 전용" in authenticated.text
        assert "작업공간 열기" in authenticated.text
        assert "SSH 컴퓨터 연결" not in authenticated.text
        assert "빠른 실행" not in authenticated.text
        assert "최근 원격 실행" not in authenticated.text
        assert authenticated.headers["cache-control"] == "no-store"
        assert authenticated.headers["x-content-type-options"] == "nosniff"
        assert authenticated.headers["x-frame-options"] == "SAMEORIGIN"
        assert authenticated.headers["referrer-policy"] == "no-referrer"
        assert authenticated.headers["permissions-policy"] == (
            "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
        )
        assert authenticated.headers.get_list("x-content-type-options") == ["nosniff"]
        assert authenticated.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
        assert authenticated.headers.get_list("referrer-policy") == ["no-referrer"]
        assert authenticated.headers.get_list("permissions-policy") == [
            "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
        ]
        csp = authenticated.headers["content-security-policy"]
        nonce_match = re.search(r"script-src 'self' 'nonce-([^']+)'", csp)
        assert nonce_match is not None
        assert "frame-ancestors 'self'" in csp
        assert "connect-src 'self' ws: wss:" in csp
        assert "style-src 'self' 'unsafe-inline'" in csp
        assert "upgrade-insecure-requests" not in csp
        assert authenticated.text.count(f'nonce="{nonce_match.group(1)}"') == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("secure_cookie", [True, False])
@pytest.mark.parametrize("forwarded_proto", ["https", None])
@pytest.mark.parametrize("root_path", ["", "/termroom"])
async def test_static_assets_use_same_origin_paths_independent_of_proxy_scheme(
    tmp_path: Path, secure_cookie: bool, forwarded_proto: str | None, root_path: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        secure_cookie=secure_cookie,
    )
    transport = httpx.ASGITransport(
        app=create_app(settings), root_path=root_path, raise_app_exceptions=False,
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://termroom",
        headers={
            "Host": "termroom.example.com",
            **({"X-Forwarded-Proto": forwarded_proto} if forwarded_proto else {}),
        },
    ) as client:
        response = await client.get("/")

    assert response.status_code == 401
    css_url = f'{root_path}/static/app.css?v={_static_asset_hash("app.css")}'
    script_url = f'{root_path}/static/app.js?v={_static_asset_hash("app.js")}'
    assert f'href="{css_url}"' in response.text
    assert f'src="{script_url}"' in response.text
    assert "http://termroom.example.com/static/" not in response.text
    assert "https://termroom.example.com/static/" not in response.text
    assert "upgrade-insecure-requests" not in response.headers["content-security-policy"]
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers.get_list("permissions-policy") == [
        "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
    ]


def test_static_asset_version_hashes_changed_bytes_and_caches_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "app.js"
    original = b"window.value = 1;"
    changed = b"window.value = 2;"
    path.write_bytes(original)
    expected_original = hashlib.sha256(original).hexdigest()
    expected_changed = hashlib.sha256(changed).hexdigest()
    static_asset_version.cache_clear()
    read_bytes = Path.read_bytes
    reads = 0

    def counted_read_bytes(file_path: Path) -> bytes:
        nonlocal reads
        reads += 1
        return read_bytes(file_path)

    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    assert static_asset_version(path) == expected_original
    assert static_asset_version(path) == expected_original
    assert reads == 1

    path.write_bytes(changed)
    static_asset_version.cache_clear()
    assert static_asset_version(path) == expected_changed
    assert expected_changed != expected_original
    assert reads == 2
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    static_asset_version.cache_clear()
    for filename in (
        "app.css",
        "app.js",
        "mobile_scrollback.css",
        "mobile_scrollback.js",
        "remote_run.js",
        "terminal-font.css",
        "terminal.js",
        "terminal_selection.js",
    ):
        static_asset_version(PACKAGE_ROOT / "static" / filename)


@pytest.mark.asyncio
async def test_rendered_pages_use_actual_asset_hashes_and_reuse_cached_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(
        Settings.create(root, state_dir=tmp_path / "state", access_token="test-token")
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    before_pages = static_asset_version.cache_info()
    assert before_pages.currsize == 8
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        home = await client.get("/")
        after_home = static_asset_version.cache_info()
        activity = await client.get("/activity")
        after_activity = static_asset_version.cache_info()

    assert home.status_code == activity.status_code == 200
    assert after_home.misses == before_pages.misses
    assert after_home.hits > before_pages.hits
    for filename, tag in (
        ("app.css", "href"),
        ("mobile_scrollback.css", "href"),
        ("app.js", "src"),
    ):
        url = f'/static/{filename}?v={_static_asset_hash(filename)}'
        assert f'{tag}="{url}"' in home.text
        assert f'{tag}="{url}"' in activity.text
    for filename in (
        "terminal_selection.js", "mobile_scrollback.js", "terminal_copy.js",
        "terminal_files_drawer.js", "workspace_run_menu.js",
    ):
        assert f'/static/{filename}' not in home.text
        assert f'/static/{filename}' not in activity.text
    assert after_activity.misses == after_home.misses
    assert after_activity.hits > after_home.hits


@pytest.mark.asyncio
async def test_workspace_display_name_updates_header_and_home_without_renaming_folder(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project-folder"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project-folder")
    workspace_id = str(workspace["id"])
    original_path = workspace["path"]
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        page = await client.get(f"/w/{workspace_id}/files")
        assert page.status_code == 200
        assert f'action="/w/{workspace_id}/name"' in page.text

        renamed = await client.post(
            f"/w/{workspace_id}/name",
            data={
                "_csrf": settings.csrf_token,
                "display_name": "  집중 작업  ",
            },
            follow_redirects=False,
        )
        assert renamed.status_code == 303
        assert renamed.headers["location"] == f"/w/{workspace_id}"
        assert app.state.store.get_workspace(workspace_id)["display_name"] == "집중 작업"

        renamed_page = await client.get(f"/w/{workspace_id}/files")
        home = await client.get("/")
        assert "집중 작업" in renamed_page.text
        assert "집중 작업" in home.text

        reset = await client.post(
            f"/w/{workspace_id}/name",
            data={"_csrf": settings.csrf_token, "display_name": ""},
            follow_redirects=False,
        )
        assert reset.status_code == 303
        assert app.state.store.get_workspace(workspace_id)["display_name"] == "project-folder"

        invalid = await client.post(
            f"/w/{workspace_id}/name",
            data={"_csrf": settings.csrf_token, "display_name": "bad\nname"},
        )
        assert invalid.status_code == 400
        assert "120자 이하의 한 줄 작업공간 이름" in invalid.text

    refreshed = app.state.workspaces.require(workspace_id)
    assert refreshed["path"] == original_path
    assert project.is_dir()


@pytest.mark.asyncio
async def test_workspace_registration_can_be_removed_without_deleting_project_or_tmux(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project-folder"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project-folder")
    workspace_id = str(workspace["id"])
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    app.state.store.replace_workspace_commands(workspace_id, ["printf keep-running"])
    app.state.store.add_command(workspace_id, terminal["id"], "printf keep-running")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await _login(client)
            page = await client.get(f"/w/{workspace_id}/terminal")
            assert page.status_code == 200
            assert f'action="/w/{workspace_id}/remove"' in page.text
            assert "작업공간 등록 해제" in page.text

            removed = await client.post(
                f"/w/{workspace_id}/remove",
                data={"_csrf": settings.csrf_token},
                follow_redirects=False,
            )
            assert removed.status_code == 303
            assert removed.headers["location"] == "/?workspace_removed=1"

            home = await client.get(removed.headers["location"])
            assert "작업공간 등록을 해제했습니다" in home.text
            assert "project-folder" not in home.text

        assert app.state.store.get_workspace(workspace_id) is None
        assert app.state.store.get_terminal(str(terminal["id"])) is None
        assert project.is_dir()
        assert (
            subprocess.run(
                ["tmux", "has-session", "-t", str(workspace["tmux_session"])],
                check=False,
                capture_output=True,
            ).returncode
            == 0
        )
        reopened = app.state.workspaces.open("project-folder")
        assert reopened["id"] != workspace_id
        assert reopened["path"] == project
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_remote_workspace_registration_removal_keeps_computer(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Remote QA",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="existing_key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    workspace = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/project", "remote-project"
    )
    terminal = app.state.store.create_terminal(workspace["id"], "shell", "@qa")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        removed = await client.post(
            f"/w/{workspace['id']}/remove",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )

    assert removed.status_code == 303
    assert app.state.store.get_workspace(str(workspace["id"])) is None
    assert app.state.store.get_terminal(str(terminal["id"])) is None
    assert app.state.store.get_computer(str(computer["id"])) is not None


@pytest.mark.asyncio
async def test_workspace_with_remote_run_source_cannot_be_unregistered(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    computer = app.state.store.create_computer(
        name="Runner",
        ssh_alias="",
        host="runner.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAA",
        host_fingerprint="SHA256:test",
    )
    run_id = str(uuid.uuid4())
    app.state.store.create_remote_run(
        {
            "id": run_id,
            "source_kind": "workspace",
            "source_workspace_id": str(workspace["id"]),
            "source_path": ".",
            "source_label": "project",
            "source_url": None,
            "source_options_json": "{}",
            "source_revision": None,
            "source_size": None,
            "target_computer_id": str(computer["id"]),
            "command": "python main.py",
            "run_base": "/tmp/termroom-runs",
            "state": "preparing",
            "phase": "copying",
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        blocked = await client.post(
            f"/w/{workspace['id']}/remove",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )
        assert blocked.status_code == 303
        assert "error=" in blocked.headers["location"]
        assert app.state.store.get_workspace(str(workspace["id"])) is not None

        app.state.store.delete_remote_run(run_id)
        removed = await client.post(
            f"/w/{workspace['id']}/remove",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )

    assert removed.status_code == 303
    assert app.state.store.get_workspace(str(workspace["id"])) is None
    assert project.is_dir()


@pytest.mark.asyncio
async def test_terminal_activity_apis_share_read_state_across_browser_sessions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    workspace_id = str(workspace["id"])
    terminal = app.state.store.create_terminal(
        workspace_id,
        "shell",
        "@1",
        activity_at=_terminal_activity_seconds(10),
    )
    managed = app.state.store.create_terminal(
        workspace_id,
        "Run",
        "@2",
        role="file_run",
        managed_run_id="run-managed",
        activity_at=_terminal_activity_seconds(999),
    )
    terminal_id = str(terminal["id"])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as first, httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as second:
        await _login(first)
        await _login(second)

        initial = await first.get(
            "/api/terminal-activity/summary", params={"workspace_id": workspace_id}
        )
        assert initial.status_code == 200
        assert initial.json()["unread_count"] == 0
        assert [item["terminal_id"] for item in initial.json()["terminals"]] == [
            terminal_id
        ]
        assert str(managed["id"]) not in initial.text

        app.state.store.observe_terminal_activity(
            workspace_id,
            [{"tmux_window": "@1", "activity_at": _terminal_activity_seconds(20)}],
        )
        workspace_view = await first.get(
            f"/api/workspaces/{workspace_id}/terminal-activity"
        )
        assert workspace_view.status_code == 200
        assert workspace_view.json()["unread_count"] == 1
        assert workspace_view.json()["latest_unread_terminal_id"] == terminal_id

        second_baseline = await second.get(
            "/api/terminal-activity/summary", params={"workspace_id": workspace_id}
        )
        assert second_baseline.status_code == 200
        assert second_baseline.json()["unread_count"] == 1

        app.state.store.acknowledge_terminal_activity(
            terminal_id,
            observed_activity_at=_terminal_activity_seconds(20),
        )
        shared_read = await first.get(
            "/api/terminal-activity/summary", params={"workspace_id": workspace_id}
        )
        assert shared_read.status_code == 200
        assert shared_read.json()["unread_count"] == 0

        app.state.store.observe_terminal_activity(
            workspace_id,
            [{"tmux_window": "@1", "activity_at": _terminal_activity_seconds(30)}],
        )
        shared_new_output = await second.get(
            "/api/terminal-activity/summary", params={"workspace_id": workspace_id}
        )
        assert shared_new_output.status_code == 200
        assert shared_new_output.json()["unread_count"] == 1
        assert managed["id"] != terminal_id
        missing_workspace = await first.get(
            "/api/workspaces/missing/terminal-activity"
        )
        assert missing_workspace.status_code == 404


@pytest.mark.asyncio
async def test_home_lists_remote_runs_without_polling_and_schedules_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU QA",
        ssh_alias="",
        host="gpu.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    run_id = str(uuid.uuid4())
    app.state.store.create_remote_run(
        {
            "id": run_id,
            "source_kind": "git",
            "source_workspace_id": None,
            "source_path": None,
            "source_label": "vision/model",
            "source_url": "https://example.test/vision/model.git",
            "source_options_json": '{"policy":1}',
            "source_revision": None,
            "source_size": None,
            "target_computer_id": str(computer["id"]),
            "command": "python inference.py\necho done",
            "run_base": "/home/runner/.cache/termroom/runs",
            "workspace_id": None,
            "state": "running",
            "phase": None,
            "created_at": "2026-08-09T00:00:00+00:00",
        }
    )
    def unexpected_poll(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the home page must not poll Remote Runs")

    cleanup_calls = 0

    def schedule_cleanup() -> bool:
        nonlocal cleanup_calls
        cleanup_calls += 1
        return True

    monkeypatch.setattr(app.state.remote_runs, "poll", unexpected_poll)
    monkeypatch.setattr(app.state.remote_runs, "schedule_cleanup", schedule_cleanup)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.get("/")

    assert response.status_code == 200
    assert "최근 원격 실행" in response.text
    assert "vision/model" in response.text
    assert "GPU QA" in response.text
    assert cleanup_calls == 1
    assert f'href="/remote-runs/{run_id}"' in response.text
    run_row_start = response.text.index(f'href="/remote-runs/{run_id}"')
    run_row_end = response.text.index("</a>", run_row_start)
    assert "python inference.py" not in response.text[run_row_start:run_row_end]
    assert 'data-run-state="running"' in response.text
    assert f'data-status-url="/api/remote-runs/{run_id}/status"' in response.text


@pytest.mark.asyncio
async def test_local_project_route_creates_folder_workspace_and_terminal(tmp_path: Path) -> None:
    root = tmp_path / "root"
    parent = root / "projects"
    parent.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            "/open/local/projects",
            data={
                "_csrf": settings.csrf_token,
                "root_id": app.state.workspaces.root_record["id"],
                "parent": "projects",
                "name": "새 프로젝트",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"].endswith("/terminal")
        assert (parent / "새 프로젝트").is_dir()
        workspace_id = response.headers["location"].split("/")[2]
        workspace = app.state.workspaces.require(workspace_id)
        assert workspace["path"] == parent / "새 프로젝트"
        assert app.state.store.list_terminals(workspace_id)

        terminal_page = await client.get(response.headers["location"])
        assert terminal_page.status_code == 200
        assert "로컬 작업공간" in terminal_page.text
        assert f'/api/workspaces/{workspace_id}/usage' in terminal_page.text
        assert "작업공간 사용량" in terminal_page.text

        usage = await client.get(f"/api/workspaces/{workspace_id}/usage")
        assert usage.status_code == 200
        assert usage.json()["estimated"] is True
        assert usage.json()["state"] == "fresh"
        assert usage.json()["sample"]["process_count"] >= 1
        assert usage.json()["last_checked_at"].endswith("Z")

        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "operation", "expected_status", "form_data"),
    [
        ("GET", "/w/{workspace_id}/terminal", "ensure_workspace", 200, {}),
        ("GET", "/w/{workspace_id}/recent", "ensure_workspace", 200, {}),
        ("POST", "/api/workspaces", "ensure_workspace", 303, {"path": "project"}),
        ("GET", "/w/{workspace_id}/files", "session_exists", 200, {}),
        ("GET", "/", "existing_sessions", 200, {}),
        ("POST", "/w/{workspace_id}/terminals", "create_terminal", 303, {"name": "logs"}),
        (
            "POST", "/w/{workspace_id}/terminals/{terminal_id}",
            "rename_terminal", 303, {"name": "renamed"},
        ),
        (
            "POST", "/w/{workspace_id}/terminals/{terminal_id}",
            "close_terminal", 303, {"action": "delete"},
        ),
        (
            "GET", "/w/{workspace_id}/terminal/{terminal_id}/scrollback",
            "capture_scrollback", 200, {},
        ),
        pytest.param(
            "GET", "/w/{workspace_id}/files", "files.list_dir", 200, {},
            id="local_file_io_list",
        ),
        pytest.param(
            "GET", "/w/{workspace_id}/view/notes.txt", "files.stat", 200, {},
            id="local_file_io_stat",
        ),
        pytest.param(
            "GET", "/w/{workspace_id}/edit/notes.txt", "files.read_text", 200, {},
            id="local_file_io_read",
        ),
        pytest.param(
            "POST", "/w/{workspace_id}/edit/notes.txt", "files.write_text", 303,
            {"content": "updated owned fixture\n"}, id="local_file_io_write",
        ),
        pytest.param(
            "GET", "/w/{workspace_id}/view/notes.txt", "files.read_text_preview", 200, {},
            id="local_file_io_preview",
        ),
    ],
)
async def test_slow_local_workspace_io_keeps_core_responsive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    operation: str,
    expected_status: int,
    form_data: dict[str, str],
) -> None:
    root = tmp_path / "root"
    (root / "project").mkdir(parents=True)
    settings = Settings.create(root, state_dir=tmp_path / "state", access_token="test-token")
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    service_name, _, method_name = operation.rpartition(".")
    service = getattr(app.state, service_name or "terminals")
    if service_name == "files":
        (root / "project" / "notes.txt").write_text("owned fixture\n", encoding="utf-8")
        if method_name == "write_text":
            snapshot = service.read_text(workspace["path"], "notes.txt")
            form_data = {
                **form_data, "digest": snapshot.digest, "mtime_ns": str(snapshot.mtime_ns),
            }
    original = getattr(service, method_name)
    entered = threading.Event()
    release = threading.Event()

    def delayed_operation(*args, **kwargs):  # type: ignore[no-untyped-def]
        entered.set()
        assert release.wait(3), "isolated Local I/O hold was not released"
        return original(*args, **kwargs)

    monkeypatch.setattr(service, method_name, delayed_operation)
    # An independent watchdog must release even if the application's loop blocks.
    watchdog = threading.Timer(2, release.set)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        started = perf_counter()
        pending = asyncio.create_task(
            client.request(
                method,
                path.format(workspace_id=workspace["id"], terminal_id=terminal["id"]),
                data=(
                    {
                        "_csrf": settings.csrf_token,
                        "root_id": app.state.workspaces.root_record["id"],
                        **form_data,
                    } if method == "POST" else None
                ),
            )
        )
        watchdog.start()
        try:
            assert await asyncio.to_thread(entered.wait, 1), "Local I/O path was not reached"
            health = await client.get("/health")
            elapsed_ms = (perf_counter() - started) * 1000
            assert health.status_code == 200 and health.text == "ok"
            assert not release.is_set(), (
                f"Core blocked until Local I/O release ({elapsed_ms:.1f}ms)"
            )
            print(f"{operation}: /health progressed while Local I/O held, {elapsed_ms:.1f}ms")
        finally:
            release.set()
            watchdog.cancel()
            watchdog.join()
            response = await pending
        assert response.status_code == expected_status


@pytest.mark.asyncio
async def test_concurrent_local_terminal_open_preserves_one_tmux_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    (root / "project").mkdir(parents=True)
    app = create_app(Settings.create(root, state_dir=tmp_path / "state", access_token="test-token"))
    workspace = app.state.workspaces.open("project")
    original = app.state.terminals.session_exists
    simultaneous = threading.Barrier(2, timeout=1)

    def fresh_session(*args, **kwargs):  # type: ignore[no-untyped-def]
        exists = original(*args, **kwargs)
        if not exists:
            # A serialized opener cannot reach the barrier twice.
            with suppress(threading.BrokenBarrierError):
                simultaneous.wait()
        return exists

    monkeypatch.setattr(app.state.terminals, "session_exists", fresh_session)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        responses = await asyncio.gather(
            client.get(f"/w/{workspace['id']}/terminal"),
            client.get(f"/w/{workspace['id']}/terminal"),
        )
    assert [response.status_code for response in responses] == [200, 200]
    assert len(app.state.store.list_terminals(str(workspace["id"]))) == 1


@pytest.mark.asyncio
async def test_terminal_page_canonicalizes_stale_terminal_query(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        initial = await client.get(
            f"/w/{workspace['id']}/terminal",
            follow_redirects=False,
        )
        assert initial.status_code == 200
        terminal = app.state.store.list_terminals(str(workspace["id"]))[0]
        recovery_link = re.search(
            r'<a id="terminal-open-workspace"[^>]+>', initial.text
        )
        assert recovery_link is not None
        assert f'href="/w/{workspace["id"]}/terminal"' in recovery_link[0]
        assert "hidden" in recovery_link[0]

        stale = await client.get(
            f"/w/{workspace['id']}/terminal?terminal=missing-terminal",
            follow_redirects=False,
        )
        assert stale.status_code == 302
        assert stale.headers["location"].endswith(
            f"/w/{workspace['id']}/terminal?terminal={terminal['id']}"
        )

        canonical = await client.get(stale.headers["location"])
        assert canonical.status_code == 200
        assert f'data-terminal-id="{terminal["id"]}"' in canonical.text

    subprocess.run(
        ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
        check=False,
        capture_output=True,
    )


@pytest.mark.asyncio
async def test_terminal_page_exposes_shell_tabs_for_in_place_switching(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    first = app.state.terminals.ensure_workspace(workspace)[0]
    second = app.state.terminals.create_terminal(workspace, "logs")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            response = await client.get(
                f"/w/{workspace['id']}/terminal?terminal={first['id']}"
            )

        assert response.status_code == 200
        assert f'data-terminal-switch="{first["id"]}"' in response.text
        assert f'data-terminal-switch="{second["id"]}"' in response.text
        assert 'data-terminal-name="logs"' in response.text
        assert "data-terminal-session-name" in response.text
        assert str(workspace["tmux_session"]) in response.text
        assert 'aria-current="page"' in response.text
        assert "data-terminal-output-link" in response.text
        assert "data-terminal-manage-form" in response.text
        assert "data-terminal-name-input" in response.text
        assert f'terminal.js?v={_static_asset_hash("terminal.js")}' in response.text
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_terminal_display_screen_reader_mode_is_opt_in_and_localized(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    terminal_url = f"/w/{workspace['id']}/terminal?terminal={terminal['id']}"
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            korean = await client.get(terminal_url)

            assert korean.status_code == 200
            assert 'id="terminal-screen-reader-mode"' in korean.text
            assert 'type="checkbox"' in korean.text
            assert (
                'aria-describedby="terminal-screen-reader-mode-help"' in korean.text
            )
            assert "스크린 리더 모드" in korean.text
            assert (
                "현재 표시된 터미널 행을 스크린 리더에 노출합니다. "
                "이전 출력은 터미널 안에서 탐색하세요. "
                "이 설정은 현재 브라우저에 저장됩니다."
                in korean.text
            )

            client.cookies.set("termroom_locale", "en")
            english = await client.get(terminal_url)

            assert english.status_code == 200
            assert "Screen reader mode" in english.text
            assert (
                "Expose the displayed terminal rows to screen readers. "
                "Use native terminal scrolling for earlier output. "
                "This preference is saved in this browser."
                in english.text
            )
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_terminal_scrollback_route_forwards_history_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    calls: list[tuple[int, bool, bool]] = []
    history_output = {"value": "history-only"}

    def capture_scrollback(  # type: ignore[no-untyped-def]
        selected_workspace,
        selected_terminal,
        lines=2000,
        *,
        history_only=False,
        ansi=False,
    ) -> str:
        assert selected_workspace["id"] == workspace["id"]
        assert selected_terminal["id"] == terminal["id"]
        calls.append((int(lines), bool(history_only), bool(ansi)))
        if history_only and ansi:
            return "\x1b[31mhistory-only\x1b[0m"
        return history_output["value"] if history_only else "full-output"

    monkeypatch.setattr(app.state.terminals, "capture_scrollback", capture_scrollback)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            full = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback?recent=321"
            )
            history = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback"
                "?recent=654&history_only=1"
            )
            plain_history = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback"
                "?recent=987&history_only=1",
                headers={"Accept": "text/plain"},
            )
            styled_history = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback"
                "?recent=987&history_only=1&ansi=1",
                headers={"Accept": "text/plain"},
            )
            not_modified = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback"
                "?recent=987&history_only=1",
                headers={
                    "Accept": "text/plain",
                    "If-None-Match": plain_history.headers["etag"],
                },
            )
            history_output["value"] = "history-new"
            modified = await client.get(
                f"/w/{workspace['id']}/terminal/{terminal['id']}/scrollback"
                "?recent=987&history_only=1",
                headers={
                    "Accept": "text/plain",
                    "If-None-Match": plain_history.headers["etag"],
                },
            )

        assert full.status_code == 200
        assert "full-output" in full.text
        assert history.status_code == 200
        assert "history-only" in history.text
        assert plain_history.status_code == 200
        assert plain_history.headers["content-type"].startswith("text/plain")
        assert plain_history.headers["cache-control"] == "private, no-cache"
        assert plain_history.headers["etag"].startswith('"')
        assert plain_history.text == "history-only"
        assert styled_history.status_code == 200
        assert styled_history.text == "\x1b[31mhistory-only\x1b[0m"
        assert not_modified.status_code == 304
        assert not_modified.text == ""
        assert not_modified.headers["etag"] == plain_history.headers["etag"]
        assert modified.status_code == 200
        assert modified.text == "history-new"
        assert modified.headers["etag"] != plain_history.headers["etag"]
        assert calls == [
            (321, False, False),
            (654, True, False),
            (987, True, False),
            (987, True, True),
            (987, True, False),
            (987, True, False),
        ]
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_local_project_route_keeps_created_folder_when_tmux_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)

    def fail_workspace(_workspace):  # type: ignore[no-untyped-def]
        raise OSError("tmux unavailable")

    monkeypatch.setattr(app.state.terminals, "ensure_workspace", fail_workspace)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        created = await client.post(
            "/open/local/projects",
            data={
                "_csrf": settings.csrf_token,
                "root_id": app.state.workspaces.root_record["id"],
                "parent": ".",
                "name": "keep-after-error",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        assert (root / "keep-after-error").is_dir()

        notice = await client.get(created.headers["location"])
        assert notice.status_code == 200
        assert "폴더는 만들었지만 작업공간을 열지 못했습니다" in notice.text
        assert str(root / "keep-after-error") in notice.text
        assert "다시 열기" in notice.text


@pytest.mark.asyncio
async def test_remote_run_archive_api_normalizes_legacy_zip_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU QA",
        ssh_alias="",
        host="gpu.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )

    monkeypatch.setattr(
        app.state.ssh,
        "preflight_remote_run_target",
        lambda _computer, **_kwargs: {
            "run_base": "/home/runner/.cache/termroom/runs",
            "tools": {"bash": "/bin/bash", "tmux": "/usr/bin/tmux"},
            "available_bytes": 1024 * 1024,
            "warnings": [],
        },
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        new_page = await client.get("/remote-runs/new")
        assert new_page.status_code == 200
        assert "원격 실행" in new_page.text
        assert "GPU QA" in new_page.text
        assert "공개 Git" in new_page.text
        assert "Archive" in new_page.text
        assert "ZIP" in new_page.text

        run_id = str(uuid.uuid4())
        created = await client.post(
            "/api/remote-runs",
            json={
                "id": run_id,
                "source_kind": "zip",
                "archive_name": "private-source.zip",
                "target_computer_id": str(computer["id"]),
                "command": "python inference.py",
            },
            headers={"X-Termroom-CSRF": settings.csrf_token},
        )
        assert created.status_code == 202
        payload = created.json()
        assert payload["detail_url"] == f"/remote-runs/{run_id}"
        assert payload["archive_url"] == f"/api/remote-runs/{run_id}/archive"
        stored = app.state.store.get_remote_run(run_id)
        assert stored is not None
        assert stored["target_computer_id"] == computer["id"]
        assert stored["source_kind"] == "archive"
        assert stored["archive_format"] == "zip"
        assert stored["state"] == "preparing"
        assert stored["phase"] == "waiting_upload"

        legacy = await client.get("/runs/new")
        assert legacy.status_code == 404


@pytest.mark.asyncio
async def test_remote_run_empty_state_connects_a_remote_directly(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    transport = httpx.ASGITransport(
        app=create_app(settings), raise_app_exceptions=False
    )

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        response = await client.get("/remote-runs/new")

    assert response.status_code == 200
    assert 'href="/computers/new"' in response.text


@pytest.mark.asyncio
async def test_remote_run_input_errors_are_localized_in_korean(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU QA",
        ssh_alias="",
        host="gpu.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    target_id = str(computer["id"])
    cases = (
        (
            {
                "source_kind": "archive",
                "archive_name": "source.zip",
                "target_computer_id": "",
                "command": "printf done",
            },
            "실행할 Remote를 선택하세요",
        ),
        (
            {
                "source_kind": "archive",
                "archive_name": "source.zip",
                "target_computer_id": target_id,
                "command": "",
            },
            "실행할 명령을 입력하세요",
        ),
        (
            {
                "source_kind": "workspace",
                "source_workspace_id": "",
                "target_computer_id": target_id,
                "command": "printf done",
            },
            "snapshot으로 보낼 Workspace 폴더를 선택하세요",
        ),
        (
            {
                "source_kind": "git",
                "source_url": "git@example.test:private/repo.git",
                "target_computer_id": target_id,
                "command": "printf done",
            },
            "공개 HTTPS clone URL을 입력하세요",
        ),
        (
            {
                "source_kind": "archive",
                "archive_format": "tar.gz",
                "archive_name": "source.tar.gz",
                "target_computer_id": target_id,
                "command": "printf done",
            },
            "현재 Archive 형식은 ZIP만 지원합니다",
        ),
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        for payload, expected in cases:
            response = await client.post(
                "/api/remote-runs",
                json={"id": str(uuid.uuid4()), **payload},
                headers={"X-Termroom-CSRF": settings.csrf_token},
            )
            assert response.status_code == 400
            message = response.json()["error"]
            assert expected in message
            assert "Remote Run" not in message
            assert "Git repository" not in message


@pytest.mark.asyncio
async def test_remote_run_preparation_error_detail_never_leaks_raw_english(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU QA",
        ssh_alias="",
        host="gpu.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    run_id = str(uuid.uuid4())
    app.state.store.create_remote_run(
        {
            "id": run_id,
            "source_kind": "workspace",
            "source_workspace_id": None,
            "source_path": ".",
            "source_label": "source",
            "source_url": None,
            "source_options_json": '{"policy":1}',
            "source_revision": None,
            "source_size": None,
            "target_computer_id": str(computer["id"]),
            "command": "printf done",
            "run_base": "/home/runner/.cache/termroom/runs",
            "workspace_id": None,
            "state": "failed",
            "phase": None,
            "error_code": "prepare_failed",
            "error_detail": "Remote Run work root is invalid",
            "created_at": "2026-08-09T00:00:00+00:00",
        }
    )
    assert app.state.store.transition_remote_run(
        run_id,
        expected_states={"failed"},
        error_code="prepare_failed",
        error_detail="Remote Run work root is invalid",
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        page = await client.get(f"/remote-runs/{run_id}")
        status = await client.get(f"/api/remote-runs/{run_id}/status")

    expected = "원격 작업공간을 준비하지 못했습니다"
    assert page.status_code == 200
    assert expected in page.text
    assert "Remote Run work root is invalid" not in page.text
    assert status.status_code == 200
    assert status.json()["error_detail"] == expected + "."


@pytest.mark.asyncio
async def test_remote_run_redirects_to_existing_workspace_terminal_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU QA",
        ssh_alias="",
        host="gpu.example.test",
        port=22,
        username="runner",
        identity_file="",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    run_id = str(uuid.uuid4())
    run_base = "/home/runner/.cache/termroom/runs"
    run, created = app.state.store.create_remote_run(
        {
            "id": run_id,
            "source_kind": "archive",
            "archive_format": "zip",
            "source_workspace_id": None,
            "source_path": None,
            "source_label": "source.zip",
            "source_url": None,
            "source_options_json": '{"archive_name":"source.zip","policy":1}',
            "source_revision": None,
            "source_size": 10,
            "target_computer_id": str(computer["id"]),
            "command": "python main.py",
            "run_base": run_base,
            "workspace_id": None,
            "state": "finished",
            "phase": None,
            "created_at": "2026-08-09T00:00:00+00:00",
        }
    )
    assert created is True
    workspace = app.state.workspaces.open_remote_run(
        run,
        f"termroom-run-{run_id}",
        f"{run_base}/{run_id}/work",
    )
    terminal = app.state.store.create_terminal(
        workspace["id"], "run", "@run", role="remote_run", managed_run_id=run_id
    )
    monkeypatch.setattr(
        app.state.ssh,
        "ensure_workspace",
        lambda _workspace: [terminal],
    )

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        detail = await client.get(f"/remote-runs/{run_id}", follow_redirects=False)
        assert detail.status_code == 303
        assert detail.headers["location"] == f"/w/{workspace['id']}/terminal"

        failed_action = await client.get(
            f"/remote-runs/{run_id}?error=server+offline",
            follow_redirects=False,
        )
        assert failed_action.status_code == 303
        assert failed_action.headers["location"].startswith(
            f"/w/{workspace['id']}/terminal?error="
        )

        terminal_page = await client.get(detail.headers["location"])
        assert terminal_page.status_code == 200
        assert "GPU QA" in terminal_page.text
        assert "원격 실행 작업공간" in terminal_page.text
        assert "로컬 전용" not in terminal_page.text
        assert "source.zip" in terminal_page.text
        assert f"/w/{workspace['id']}/files" in terminal_page.text
        assert "python main.py" in terminal_page.text
        assert 'value="rename"' not in terminal_page.text
        assert 'value="delete"' not in terminal_page.text

        blocked = await client.post(
            f"/w/{workspace['id']}/terminals/{terminal['id']}",
            data={
                "_csrf": settings.csrf_token,
                "action": "delete",
            },
            follow_redirects=False,
        )
        assert blocked.status_code == 303
        assert "error=" in blocked.headers["location"]
        assert app.state.store.get_terminal(str(terminal["id"])) is not None

    assert workspace["id"] not in {
        item["id"] for item in app.state.workspaces.list_recent()
    }


@pytest.mark.asyncio
async def test_home_warns_when_core_is_bound_beyond_loopback(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        host="0.0.0.0",
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.get("/")

        assert response.status_code == 200
        assert "네트워크 공개" in response.text


@pytest.mark.asyncio
async def test_running_core_rejects_mixed_runtime_after_package_files_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        monkeypatch.setattr("termroom.app.runtime_stamp", lambda: "new-runtime")
        response = await client.get("/")
        api_response = await client.post(
            "/api/remote-runs",
            headers={"Accept": "application/json"},
            json={},
        )

    assert response.status_code == 503
    assert response.headers["x-termroom-restart-required"] == "1"
    assert "termroom ." in response.text
    assert "The running Core is using older code" in response.text
    assert api_response.status_code == 503
    assert api_response.headers["x-termroom-restart-required"] == "1"
    assert api_response.headers["content-type"].startswith("application/json")
    assert api_response.json() == {
        "ok": False,
        "code": "restart_required",
        "error": "Termroom이 업데이트되었습니다. Core를 다시 시작한 뒤 이 페이지를 새로고침하세요.",
    }


@pytest.mark.asyncio
async def test_workspace_picker_does_not_expose_files_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "project").mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)

        response = await client.get("/open/local?path=..")

        assert response.status_code == 403
        assert str(tmp_path.parent) not in response.text


@pytest.mark.asyncio
async def test_workspace_picker_hides_dot_directories_by_default(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "project").mkdir()
    (root / ".venv").mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)

        default_view = await client.get("/open/local")
        hidden_view = await client.get("/open/local?hidden=1")

        assert "project" in default_view.text
        assert ".venv" not in default_view.text
    assert ".venv" in hidden_view.text


@pytest.mark.asyncio
async def test_local_workspace_picker_makes_empty_root_selection_action_obvious(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    selected = tmp_path / "selected"
    selected.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    root_id = str(app.state.store.ensure_root(selected)["id"])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        response = await client.get(f"/open/local?root={root_id}")

    assert response.status_code == 200
    assert f'href="/open/local?root={root_id}#folder-browser"' in response.text
    assert 'id="folder-browser"' in response.text
    assert '<span class="breadcrumb-current" aria-current="location">selected</span>' in (
        response.text
    )
    assert response.text.index('class="folder-browser-selection"') < response.text.index(
        'class="folder-browser-list"'
    )


@pytest.mark.asyncio
async def test_workspace_files_hide_dot_directories_but_keep_dotfiles(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    (project / ".github").mkdir()
    (project / ".github" / "workflow.yml").write_text("name: qa\n", encoding="utf-8")
    (project / ".env").write_text("APP_VALUE=visible-after-login\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        default_view = await client.get(f"/w/{workspace['id']}/files")
        noise_view = await client.get(f"/w/{workspace['id']}/files?noise=1")

        assert ".env" in default_view.text
        assert ".github" not in default_view.text
        assert "숨김·캐시 1개 표시" in default_view.text
        assert ".github" in noise_view.text

        env_view = await client.get(f"/w/{workspace['id']}/view/.env")
        assert env_view.status_code == 200
        assert "민감한 정보가 들어갈 수 있는 파일입니다" in env_view.text
        assert 'id="file-share"' not in env_view.text

        recent = await client.get(f"/w/{workspace['id']}/recent")
        assert ".env" not in recent.text


@pytest.mark.asyncio
async def test_file_upload_view_download_and_recent_flow(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    header_filename = 'line\rbreak"\\.txt'
    (project / header_filename).write_bytes(b"safe header\n")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    app.state.terminals.ensure_workspace(workspace)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        upload = await client.post(
            f"/w/{workspace['id']}/files/upload",
            data={"_csrf": settings.csrf_token, "parent": ".", "overwrite": "0"},
            files={"files": ("result.csv", b"name,value\nalpha,1\n", "text/csv")},
            follow_redirects=False,
        )
        assert upload.status_code == 303
        assert (project / "result.csv").read_bytes() == b"name,value\nalpha,1\n"

        view = await client.get(f"/w/{workspace['id']}/view/result.csv")
        assert view.status_code == 200
        assert "CSV 미리보기" in view.text
        assert "alpha" in view.text
        assert "내용 복사" in view.text
        assert 'id="file-share"' in view.text

        download = await client.get(f"/w/{workspace['id']}/download/result.csv")
        assert download.status_code == 200
        assert download.content == b"name,value\nalpha,1\n"
        assert "attachment" in download.headers["content-disposition"]

        special_download = await client.get(
            f"/w/{workspace['id']}/download/{quote(header_filename, safe='')}"
        )
        assert special_download.status_code == 200
        assert special_download.content == b"safe header\n"
        disposition = special_download.headers["content-disposition"]
        assert "\r" not in disposition
        assert "\n" not in disposition
        assert "%0D" in disposition

        recent = await client.get(f"/w/{workspace['id']}/recent")
        assert recent.status_code == 200
        assert "result.csv" in recent.text

        with (project / "result.csv").open("ab") as handle:
            handle.write(b"beta,2\n")
        growing = await client.get(f"/w/{workspace['id']}/recent")
        assert growing.status_code == 200
        assert "증가 중" in growing.text


@pytest.mark.asyncio
async def test_file_browser_can_download_selected_files_and_folders_as_zip(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    nested = project / "output"
    nested.mkdir(parents=True)
    (project / "a.txt").write_text("alpha\n", encoding="utf-8")
    (nested / "b.txt").write_text("beta\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        browser = await client.get(f"/w/{workspace['id']}/files")
        assert browser.status_code == 200
        assert "ZIP으로 다운로드" in browser.text
        assert 'data-file-select' in browser.text

        archive = await client.post(
            f"/w/{workspace['id']}/files/archive",
            data={
                "_csrf": settings.csrf_token,
                "parent": ".",
                "paths": ["a.txt", "output"],
            },
        )

    assert archive.status_code == 200
    assert archive.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        assert set(bundle.namelist()) == {"a.txt", "output/", "output/b.txt"}
        assert bundle.read("a.txt") == b"alpha\n"
        assert bundle.read("output/b.txt") == b"beta\n"


@pytest.mark.asyncio
async def test_file_browser_searches_subfolders_and_downloads_one_folder_as_zip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    reports = project / "reports"
    reports.mkdir(parents=True)
    (project / "report-final.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (project / "notes.txt").write_text("notes\n", encoding="utf-8")
    (reports / "nested-report.txt").write_text("nested\n", encoding="utf-8")
    dependency = project / "node_modules"
    dependency.mkdir()
    (dependency / "hidden-report.txt").write_text("hidden\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        with monkeypatch.context() as search_guard:
            search_guard.setattr(
                app.state.files,
                "list_dir",
                lambda *_args, **_kwargs: pytest.fail(
                    "Recursive search must not pre-list the current directory"
                ),
            )
            search = await client.get(
                f"/w/{workspace['id']}/files", params={"q": "report"}
            )
        assert search.status_code == 200
        assert "report-final.csv" in search.text
        assert "nested-report.txt" in search.text
        assert "reports" in search.text
        assert "hidden-report.txt" not in search.text
        assert "notes.txt" not in search.text
        assert 'value="report"' in search.text
        assert "현재 폴더와 하위 폴더에서 이름 검색" in search.text
        assert "현재 폴더와 모든 하위 폴더" in search.text
        assert "data-live-file-search" in search.text
        assert 'id="file-results"' in search.text
        assert 'id="file-bulk-form"' in search.text
        assert "data-file-select" not in search.text
        assert 'data-file-search-metadata' in search.text

        partial = await client.get(
            f"/w/{workspace['id']}/files",
            params={"q": "report"},
            headers={"X-Termroom-Partial": "file-results"},
        )
        assert partial.status_code == 200
        assert "report-final.csv" in partial.text
        assert "nested-report.txt" in partial.text
        assert "notes.txt" not in partial.text
        assert "data-file-select" not in partial.text
        assert "<!doctype html>" not in partial.text

        cleared = await client.get(
            f"/w/{workspace['id']}/files",
            headers={"X-Termroom-Partial": "file-results"},
        )
        assert cleared.status_code == 200
        assert "data-file-select" in cleared.text

        hidden = await client.get(
            f"/w/{workspace['id']}/files",
            params={"q": "hidden-report", "noise": 1},
        )
        assert hidden.status_code == 200
        assert "hidden-report.txt" in hidden.text

        archive = await client.get(f"/w/{workspace['id']}/archive/reports")

    assert archive.status_code == 200
    assert archive.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        assert set(bundle.namelist()) == {"reports/", "reports/nested-report.txt"}
        assert bundle.read("reports/nested-report.txt") == b"nested\n"


@pytest.mark.asyncio
async def test_open_workspace_flow_chooses_computer_then_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    (root / "local-project").mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    app.state.workspaces.open("local-project")
    computer = app.state.store.create_computer(
        name="Build server",
        ssh_alias="",
        host="build.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    first = app.state.workspaces.open_remote(str(computer["id"]), "/srv/api", "api")
    second = app.state.workspaces.open_remote(str(computer["id"]), "/data/jobs", "jobs")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        with monkeypatch.context() as counts_guard:
            counts_guard.setattr(
                app.state.store,
                "list_workspaces_for_root",
                lambda *_args: pytest.fail(
                    "Workspace hub must not query once per Local root"
                ),
            )
            counts_guard.setattr(
                app.state.store,
                "list_workspaces_for_computer",
                lambda *_args: pytest.fail(
                    "Workspace hub must not query once per Remote"
                ),
            )
            computers = await client.get("/open")
        assert computers.status_code == 200
        assert "어느 컴퓨터에서 열까요?" in computers.text
        assert "Build server" in computers.text
        assert "작업공간 1개" in computers.text
        assert "작업공간 2개" in computers.text

        picker = await client.get(f"/open/{computer['id']}")
        assert picker.status_code == 200
        assert f'/w/{first["id"]}' in picker.text
        assert f'/w/{second["id"]}' in picker.text
        assert f'action="/w/{first["id"]}/remove"' in picker.text
        assert f'name="return_computer_id" value="{computer["id"]}"' in picker.text
        assert "등록 해제" in picker.text
        assert "새 작업공간 추가" in picker.text
        assert "연결 설정" in picker.text

        removed = await client.post(
            f'/w/{first["id"]}/remove',
            data={
                "_csrf": settings.csrf_token,
                "return_computer_id": computer["id"],
            },
            follow_redirects=False,
        )
        assert removed.status_code == 303
        assert removed.headers["location"] == (
            f'/open/{computer["id"]}?workspace_removed=1'
        )

        refreshed = await client.get(removed.headers["location"])
        assert "작업공간 등록을 해제했습니다" in refreshed.text
        assert f'/w/{first["id"]}' not in refreshed.text
        assert f'/w/{second["id"]}' in refreshed.text


@pytest.mark.asyncio
async def test_open_workspace_keeps_computer_hub_before_first_remote(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.get("/open", follow_redirects=False)

    assert response.status_code == 200
    assert "이 컴퓨터" in response.text
    assert "컴퓨터 연결" in response.text
    assert 'href="/open/local"' in response.text
    assert 'href="/computers/new"' in response.text


@pytest.mark.asyncio
async def test_ssh_only_mode_hides_and_rejects_local_workspaces(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "local-project").mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        allow_local_workspaces=False,
    )
    app = create_app(settings)
    local_workspace = app.state.workspaces.open("local-project")
    computer = app.state.store.create_computer(
        name="Build server",
        ssh_alias="",
        host="build.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    remote_workspace = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/api", "Remote API"
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        home = await client.get("/")
        hub = await client.get("/open")
        local_picker = await client.get("/open/local")
        local_browser = await client.get("/api/local/browse-directories")
        add_location = await client.post(
            "/open/local/locations",
            data={"_csrf": settings.csrf_token, "path": str(root)},
        )
        create_project = await client.post(
            "/open/local/projects",
            data={
                "_csrf": settings.csrf_token,
                "root_id": local_workspace["root_id"],
                "parent": ".",
                "name": "blocked-project",
            },
        )
        open_local = await client.post(
            "/api/workspaces",
            data={
                "_csrf": settings.csrf_token,
                "root_id": local_workspace["root_id"],
                "path": "local-project",
            },
        )
        local_page = await client.get(f"/w/{local_workspace['id']}")
        local_usage = await client.get(
            f"/api/workspaces/{local_workspace['id']}/usage"
        )
        remote_page = await client.get(
            f"/w/{remote_workspace['id']}", follow_redirects=False
        )

    assert home.status_code == 200
    assert "local-project" not in home.text
    assert "Remote API" in home.text
    assert hub.status_code == 200
    assert 'href="/open/local"' not in hub.text
    assert "Build server" in hub.text
    assert local_picker.status_code == 404
    assert local_browser.status_code == 404
    assert add_location.status_code == 404
    assert create_project.status_code == 404
    assert open_local.status_code == 404
    assert local_page.status_code == 404
    assert local_usage.status_code == 404
    assert remote_page.status_code == 303
    assert remote_page.headers["location"] == f"/w/{remote_workspace['id']}/terminal"


@pytest.mark.asyncio
async def test_local_workspace_picker_can_add_another_folder_location(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    other = tmp_path / "other-disk"
    project = other / "project-b"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        added = await client.post(
            "/open/local/locations",
            data={"_csrf": settings.csrf_token, "path": str(other)},
            follow_redirects=False,
        )
        assert added.status_code == 303
        location_url = httpx.URL(added.headers["location"])
        root_id = location_url.params["root"]

        picker = await client.get(added.headers["location"])
        assert picker.status_code == 200
        assert "project-b" in picker.text
        assert str(other) in picker.text

        opened = await client.post(
            "/api/workspaces",
            data={
                "_csrf": settings.csrf_token,
                "root_id": root_id,
                "path": "project-b",
            },
            follow_redirects=False,
        )
        assert opened.status_code == 303
        workspace_id = opened.headers["location"].split("/")[2]
        workspace = app.state.workspaces.require(workspace_id)
        assert workspace["path"] == project


@pytest.mark.asyncio
async def test_unavailable_local_workspace_and_empty_location_can_be_unregistered(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    other = tmp_path / "detached"
    project = other / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open_local(other, "project")
    root_id = str(workspace["root_id"])
    workspace_id = str(workspace["id"])
    project.rmdir()
    other.rmdir()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        unavailable = await client.get(f"/open/local?root={root_id}")
        assert unavailable.status_code == 200
        assert "사용할 수 없음" in unavailable.text
        assert "project · 사용할 수 없음" in unavailable.text
        assert f'action="/w/{workspace_id}/remove"' in unavailable.text

        removed_workspace = await client.post(
            f"/w/{workspace_id}/remove",
            data={
                "_csrf": settings.csrf_token,
                "return_root_id": root_id,
            },
            follow_redirects=False,
        )
        assert removed_workspace.status_code == 303
        assert f"root={root_id}" in removed_workspace.headers["location"]
        assert "workspace_removed=1" in removed_workspace.headers["location"]

        empty_location = await client.get(f"/open/local?root={root_id}")
        assert f'action="/open/local/locations/{root_id}/remove"' in empty_location.text
        removed_location = await client.post(
            f"/open/local/locations/{root_id}/remove",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )
        assert removed_location.status_code == 303
        assert removed_location.headers["location"] == "/open/local?location_removed=1"

    assert app.state.store.get_workspace(workspace_id) is None
    assert app.state.store.get_root(root_id) is None


@pytest.mark.asyncio
async def test_local_location_picker_can_browse_absolute_directories(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    visible = tmp_path / "visible-location"
    visible.mkdir()
    hidden = tmp_path / ".hidden-location"
    hidden.mkdir()
    (tmp_path / "not-a-folder.txt").write_text("ignore\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        api_picker = await client.get(
            "/api/local/browse-directories",
            params={"path": str(tmp_path)},
        )
        picker = await client.get(
            "/open/local",
            params={"browse_location": "1", "location_path": str(tmp_path)},
        )
        hidden_picker = await client.get(
            "/open/local",
            params={
                "browse_location": "1",
                "location_path": str(tmp_path),
                "location_hidden": "1",
            },
        )

    assert api_picker.status_code == 200
    api_data = api_picker.json()
    assert api_data["ok"] is True
    assert api_data["current"] == str(tmp_path)
    assert "visible-location" in {entry["name"] for entry in api_data["entries"]}
    assert picker.status_code == 200
    assert "폴더 찾아보기" in picker.text
    assert "현재 폴더 열기" in picker.text
    assert "취소" in picker.text
    assert 'data-close-popover' in picker.text
    assert 'data-folder-picker-url="/api/local/browse-directories"' in picker.text
    assert "data-folder-picker-open" in picker.text
    assert "data-folder-path=" in picker.text
    assert str(tmp_path) in picker.text
    assert "visible-location" in picker.text
    assert ".hidden-location" not in picker.text
    assert "not-a-folder.txt" not in picker.text
    assert ".hidden-location" in hidden_picker.text


@pytest.mark.asyncio
async def test_remote_workspace_picker_renders_browsable_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Build server",
        ssh_alias="",
        host="build.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )

    def fake_browse(  # type: ignore[no-untyped-def]
        _computer, remote_path=None, *, show_hidden=False
    ):
        assert str(_computer["id"]) == str(computer["id"])
        assert remote_path is None
        assert show_hidden is False
        return {
            "current": "/home/dev",
            "parent": "/home",
            "entries": [
                {"name": "projects", "path": "/home/dev/projects"},
                {"name": "work", "path": "/home/dev/work"},
            ],
            "hidden_count": 1,
            "show_hidden": False,
        }

    monkeypatch.setattr(app.state.ssh, "list_browse_directories", fake_browse)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        api_picker = await client.get(f"/api/computers/{computer['id']}/browse-directories")
        picker = await client.get(f"/open/{computer['id']}?browse=1")

    assert api_picker.status_code == 200
    api_data = api_picker.json()
    assert api_data["ok"] is True
    assert api_data["current"] == "/home/dev"
    assert {entry["name"] for entry in api_data["entries"]} == {"projects", "work"}
    assert picker.status_code == 200
    assert "폴더 찾아보기" in picker.text
    assert "이 위치에 새 프로젝트" in picker.text
    assert "data-folder-picker-submit" not in picker.text
    assert "data-folder-picker-default-actions" not in picker.text
    assert "data-new-project" in picker.text
    browse_url = f'/api/computers/{computer["id"]}/browse-directories'
    assert f'data-folder-picker-url="{browse_url}"' in picker.text
    assert "data-folder-picker-open" in picker.text
    assert "data-folder-path=" in picker.text
    assert "/home/dev" in picker.text
    assert "projects" in picker.text
    assert "work" in picker.text
    assert "현재 폴더 열기" in picker.text
    assert "닫기" in picker.text
    assert f'href="/open/{computer["id"]}"' in picker.text


@pytest.mark.asyncio
async def test_remote_workspace_picker_can_close_after_browse_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="en",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Offline server",
        ssh_alias="",
        host="offline.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )

    def fail_browse(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise SSHBackendError("SSH connection failed")

    monkeypatch.setattr(app.state.ssh, "list_browse_directories", fail_browse)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        api_response = await client.get(
            f"/api/computers/{computer['id']}/browse-directories"
        )
        response = await client.get(f"/open/{computer['id']}?browse=1")

    assert api_response.status_code == 400
    assert api_response.json() == {"ok": False, "error": "SSH connection failed"}
    assert response.status_code == 200
    assert "SSH connection failed" in response.text
    assert "닫기" in response.text
    assert f'href="/open/{computer["id"]}"' in response.text


@pytest.mark.asyncio
async def test_remote_project_route_creates_workspace_from_one_folder_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU Server",
        ssh_alias="",
        host="gpu.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    created_path = "/workspace/새 프로젝트"

    def create_project(_computer, parent, name):  # type: ignore[no-untyped-def]
        assert str(_computer["id"]) == str(computer["id"])
        assert parent == "/workspace"
        assert name == "새 프로젝트"
        return created_path

    def ensure_workspace(workspace):  # type: ignore[no-untyped-def]
        if not app.state.store.list_terminals(str(workspace["id"])):
            app.state.store.create_terminal(str(workspace["id"]), "shell", "@1")
        return app.state.store.list_terminals(str(workspace["id"]))

    monkeypatch.setattr(app.state.ssh, "create_project_directory", create_project)
    monkeypatch.setattr(app.state.ssh, "ensure_workspace", ensure_workspace)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/computers/{computer['id']}/projects",
            data={
                "_csrf": settings.csrf_token,
                "parent": "/workspace",
                "name": "새 프로젝트",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"].endswith("/terminal")
    workspace = app.state.store.find_remote_workspace(str(computer["id"]), created_path)
    assert workspace is not None
    assert workspace["display_name"] == "새 프로젝트"
    assert app.state.store.list_terminals(str(workspace["id"]))


@pytest.mark.asyncio
async def test_remote_project_route_keeps_created_folder_when_workspace_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="GPU Server",
        ssh_alias="",
        host="gpu.example",
        port=22,
        username="dev",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    created_path = "/workspace/keep-me"
    monkeypatch.setattr(
        app.state.ssh,
        "create_project_directory",
        lambda *_args, **_kwargs: created_path,
    )
    monkeypatch.setattr(
        app.state.workspaces,
        "open_remote",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/computers/{computer['id']}/projects",
            data={
                "_csrf": settings.csrf_token,
                "parent": "/workspace",
                "name": "keep-me",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "project_created=%2Fworkspace%2Fkeep-me" in location
    assert "project_existing=%2Fworkspace%2Fkeep-me" in location
    assert "project_error=" in location
    assert "database+unavailable" in location


@pytest.mark.asyncio
async def test_open_workspace_requires_explicit_local_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            "/api/workspaces",
            data={"_csrf": settings.csrf_token, "path": "."},
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Local folder location is required"


@pytest.mark.asyncio
async def test_streaming_upload_endpoint_writes_and_protects_existing_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        uploaded = await client.post(
            f"/w/{workspace['id']}/files/upload-stream",
            params={"parent": ".", "filename": "stream & #?.txt", "overwrite": "false"},
            headers={"X-Termroom-CSRF": settings.csrf_token},
            content=b"first stream\n",
        )
        assert uploaded.status_code == 200
        assert uploaded.json() == {"ok": True, "name": "stream & #?.txt"}
        assert (project / "stream & #?.txt").read_bytes() == b"first stream\n"

        conflict = await client.post(
            f"/w/{workspace['id']}/files/upload-stream",
            params={"parent": ".", "filename": "stream & #?.txt", "overwrite": "false"},
            headers={"X-Termroom-CSRF": settings.csrf_token},
            content=b"must not overwrite\n",
        )
        assert conflict.status_code == 409
        assert conflict.json()["ok"] is False
        assert (project / "stream & #?.txt").read_bytes() == b"first stream\n"

        overwritten = await client.post(
            f"/w/{workspace['id']}/files/upload-stream",
            params={"parent": ".", "filename": "stream & #?.txt", "overwrite": "true"},
            headers={"X-Termroom-CSRF": settings.csrf_token},
            content=b"replaced\n",
        )
        assert overwritten.status_code == 200
        assert (project / "stream & #?.txt").read_bytes() == b"replaced\n"

        csrf_failure = await client.post(
            f"/w/{workspace['id']}/files/upload-stream",
            params={"parent": ".", "filename": "blocked.txt"},
            content=b"blocked\n",
        )
        assert csrf_failure.status_code == 403
        assert not (project / "blocked.txt").exists()


@pytest.mark.asyncio
async def test_upload_does_not_silently_overwrite_existing_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    (project / "keep.txt").write_text("old", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/w/{workspace['id']}/files/upload",
            data={"_csrf": settings.csrf_token, "parent": ".", "overwrite": "0"},
            files={"files": ("keep.txt", b"new", "text/plain")},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert (project / "keep.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.asyncio
async def test_file_flows_preserve_special_character_paths(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    special_dir = project / "결과 & logs #1?"
    special_dir.mkdir(parents=True)
    special_file = special_dir / "메모 #1?.txt"
    special_file.write_text("before\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        parent = "결과 & logs #1?"

        created = await client.post(
            f"/w/{workspace['id']}/files/create",
            data={
                "_csrf": settings.csrf_token,
                "parent": parent,
                "kind": "file",
                "name": "new & #?.txt",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        created_location = httpx.URL(created.headers["location"])
        assert created_location.params["path"] == parent
        created_page = await client.get(created.headers["location"])
        assert created_page.status_code == 200
        assert "new &amp; #?.txt" in created_page.text

        relative_file = f"{parent}/메모 #1?.txt"
        editor = await client.get(
            f"/w/{workspace['id']}/edit/{quote(relative_file, safe='/')}"
        )
        assert editor.status_code == 200
        snapshot = app.state.files.read_text(project, relative_file)
        saved = await client.post(
            f"/w/{workspace['id']}/edit/{quote(relative_file, safe='/')}",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "content": "after\n",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert "#" not in saved.headers["location"]
        saved_page = await client.get(saved.headers["location"])
        assert saved_page.status_code == 200
        assert special_file.read_text(encoding="utf-8") == "after\n"

        view = await client.get(
            f"/w/{workspace['id']}/view/{quote(relative_file, safe='/')}"
        )
        assert view.status_code == 200
        assert "path=%EA%B2%B0%EA%B3%BC" in view.text
        assert "%26" in view.text
        assert "%23" in view.text


@pytest.mark.asyncio
async def test_vim_actions_open_the_selected_file_and_save_editor_changes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    opened: list[tuple[str, str]] = []

    def open_terminal_editor(  # type: ignore[no-untyped-def]
        selected_workspace, relative_path: str
    ) -> dict[str, str]:
        opened.append((str(selected_workspace["id"]), relative_path))
        return {"id": "vim-terminal"}

    monkeypatch.setattr(
        app.state.terminals, "open_terminal_editor", open_terminal_editor
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        browser = await client.get(f"/w/{workspace['id']}/files")
        view = await client.get(f"/w/{workspace['id']}/view/note.txt")
        editor = await client.get(f"/w/{workspace['id']}/edit/note.txt")

        assert browser.status_code == 200
        assert f'action="/w/{workspace["id"]}/terminal-editor"' in browser.text
        assert "Vim" in browser.text
        assert "Vim에서 열기" in view.text
        assert 'value="save_and_vim"' in editor.text

        direct = await client.post(
            f"/w/{workspace['id']}/terminal-editor",
            data={
                "_csrf": settings.csrf_token,
                "path": "note.txt",
                "parent": ".",
            },
            follow_redirects=False,
        )
        assert direct.status_code == 303
        assert direct.headers["location"].endswith(
            f"/w/{workspace['id']}/terminal?terminal=vim-terminal"
        )

        snapshot = app.state.files.read_text(project, "note.txt")
        saved = await client.post(
            f"/w/{workspace['id']}/edit/note.txt",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "newline": "lf",
                "content": "after\n",
                "intent": "save_and_vim",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert target.read_text(encoding="utf-8") == "after\n"
        assert opened == [
            (str(workspace["id"]), "note.txt"),
            (str(workspace["id"]), "note.txt"),
        ]


@pytest.mark.asyncio
async def test_large_directories_are_paginated_in_browser(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    for index in range(205):
        (project / f"file-{index:03d}.txt").write_text(str(index), encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        first = await client.get(f"/w/{workspace['id']}/files")
        second = await client.get(f"/w/{workspace['id']}/files?page=2")

        assert first.status_code == 200
        assert "1/2 페이지 · 총 205개" in first.text
        assert "file-000.txt" in first.text
        assert "file-204.txt" not in first.text
        assert second.status_code == 200
        assert "2/2 페이지 · 총 205개" in second.text
        assert "file-204.txt" in second.text

        conflict_check = await client.post(
            f"/w/{workspace['id']}/files/upload-check",
            headers={"X-Termroom-CSRF": settings.csrf_token},
            json={"parent": ".", "names": ["file-204.txt"]},
        )
        assert conflict_check.status_code == 200
        assert conflict_check.json()["conflicts"][0]["name"] == "file-204.txt"

        duplicate_check = await client.post(
            f"/w/{workspace['id']}/files/upload-check",
            headers={"X-Termroom-CSRF": settings.csrf_token},
            json={
                "parent": ".",
                "names": ["first.txt", "second.txt", "second.txt", "first.txt"],
            },
        )
        assert duplicate_check.status_code == 400
        assert "first.txt" in duplicate_check.json()["error"]


@pytest.mark.asyncio
async def test_oversized_image_uses_download_instead_of_inline_preview(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    huge = project / "huge.png"
    with huge.open("wb") as handle:
        handle.truncate(MAX_INLINE_IMAGE_BYTES + 1)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        view = await client.get(f"/w/{workspace['id']}/view/huge.png")
        raw = await client.get(f"/w/{workspace['id']}/raw/huge.png")

        assert view.status_code == 200
        assert "브라우저 미리보기에는 너무 큰 파일입니다" in view.text
        assert "/raw/huge.png" not in view.text
        assert raw.status_code == 413


@pytest.mark.asyncio
async def test_editor_preserves_submitted_content_when_file_disappears(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "note.txt")
    target.unlink()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/w/{workspace['id']}/edit/note.txt",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "content": "my unsaved content\n",
            },
        )

    assert response.status_code == 409
    assert "저장하지 못했습니다" in response.text
    assert "my unsaved content" in response.text
    assert 'data-unsaved="1"' in response.text


@pytest.mark.asyncio
async def test_concurrent_local_editor_saves_preserve_conflicting_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    settings = Settings.create(root, state_dir=tmp_path / "state", access_token="test-token")
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "note.txt")
    original_replace = os.replace
    publishers = threading.Barrier(2, timeout=1)

    def concurrent_publish(source, destination):  # type: ignore[no-untyped-def]
        if Path(destination) == target:
            # A serialized saver cannot reach publication twice at the same time.
            with suppress(threading.BrokenBarrierError):
                publishers.wait()
        return original_replace(source, destination)

    monkeypatch.setattr(os, "replace", concurrent_publish)
    contents = ["first owned edit\n", "second owned edit\n"]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        responses = await asyncio.gather(*(
            client.post(
                f"/w/{workspace['id']}/edit/note.txt",
                data={
                    "_csrf": settings.csrf_token, "digest": snapshot.digest,
                    "mtime_ns": str(snapshot.mtime_ns), "content": content,
                },
            ) for content in contents
        ))
    assert sorted(response.status_code for response in responses) == [303, 409]
    for content, response in zip(contents, responses, strict=True):
        if response.status_code == 303:
            assert target.read_text(encoding="utf-8") == content
        else:
            assert content.strip() in response.text
            assert 'data-unsaved="1"' in response.text


@pytest.mark.asyncio
async def test_editor_conflict_marks_preserved_content_as_unsaved(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "note.txt")
    target.write_text("changed elsewhere\n", encoding="utf-8")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/w/{workspace['id']}/edit/note.txt",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "content": "my conflicted content\n",
            },
        )

    assert response.status_code == 409
    assert "외부 변경을 감지했습니다" in response.text
    assert "my conflicted content" in response.text
    assert 'data-unsaved="1"' in response.text


@pytest.mark.asyncio
async def test_editor_conflict_keeps_draft_when_reread_is_oversized(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "note.txt"
    target.write_bytes(b"before\r\n")
    settings = Settings.create(root, state_dir=tmp_path / "state", access_token="test-token")
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "note.txt")
    oversized = b"x" * (settings.max_edit_bytes + 1)
    target.write_bytes(oversized)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/w/{workspace['id']}/edit/note.txt",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "newline": "crlf",
                "content": "draft\r\nline",
            },
        )

    assert response.status_code == 409
    assert "외부 변경을 감지했습니다" in response.text
    assert "draft" in response.text
    assert 'name="newline" value="crlf"' in response.text
    assert 'data-unsaved="1"' in response.text
    assert target.read_bytes() == oversized


@pytest.mark.asyncio
async def test_save_and_run_conflict_creates_no_run_or_managed_terminal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "main.py"
    target.write_text("print('before')\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "main.py")
    target.write_text("print('changed elsewhere')\n", encoding="utf-8")
    key = str(uuid.uuid4())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        await _login(client)
        response = await client.post(
            f"/w/{workspace['id']}/edit/main.py",
            data={
                "_csrf": settings.csrf_token,
                "digest": snapshot.digest,
                "mtime_ns": str(snapshot.mtime_ns),
                "content": "print('my change')\n",
                "intent": "save_and_run",
                "file_run_idempotency_key": key,
            },
        )

    assert response.status_code == 409
    assert app.state.store.get_file_run_by_idempotency(str(workspace["id"]), key) is None
    assert app.state.store.get_managed_terminal(str(workspace["id"]), "file_run") is None
    assert "print(&#39;my change&#39;)" in response.text


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required")
async def test_file_run_http_lifecycle_is_idempotent_and_csrf_protected(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    target = project / "wait.py"
    content = (
        "import signal, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "while True: time.sleep(0.1)\n"
    )
    target.write_text(content, encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    snapshot = app.state.files.read_text(project, "wait.py")
    key = str(uuid.uuid4())
    payload = {
        "_csrf": settings.csrf_token,
        "digest": snapshot.digest,
        "mtime_ns": str(snapshot.mtime_ns),
        "content": content,
        "intent": "save_and_run",
        "file_run_idempotency_key": key,
    }
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await _login(client)
            started = await client.post(
                f"/w/{workspace['id']}/edit/wait.py",
                data=payload,
                follow_redirects=False,
            )
            assert started.status_code == 303
            run = app.state.store.get_file_run_by_idempotency(
                str(workspace["id"]), key
            )
            assert run is not None
            run_id = str(run["id"])

            replay = await client.post(
                f"/w/{workspace['id']}/edit/wait.py",
                data=payload,
                follow_redirects=False,
            )
            assert replay.status_code == 303
            assert app.state.store.get_file_run_by_idempotency(
                str(workspace["id"]), key
            )["id"] == run_id

            conflict = await client.post(
                f"/w/{workspace['id']}/edit/wait.py",
                data={**payload, "content": "print('different')\n"},
            )
            assert conflict.status_code == 409
            assert "다른 파일 내용에 이미 사용되었습니다" in conflict.text

            status_payload: dict[str, object] = {}
            for _attempt in range(40):
                status = await client.get(f"/api/file-runs/{run_id}/status")
                assert status.status_code == 200
                status_payload = status.json()
                if status_payload.get("state") == "running":
                    break
                await asyncio.sleep(0.05)
            assert status_payload["state"] == "running"

            editor_page = await client.get(str(status_payload["editor_url"]))
            terminal_page = await client.get(str(status_payload["terminal_url"]))
            for file_run_page in (editor_page, terminal_page):
                assert file_run_page.status_code == 200
                status_wrapper = re.search(
                    r"<span[^>]*data-file-run-connection(?:\s|>)[^>]*>",
                    file_run_page.text,
                )
                assert status_wrapper is not None
                assert 'role="status"' in status_wrapper.group(0)
                assert 'aria-live="polite"' in status_wrapper.group(0)
                assert 'aria-atomic="true"' in status_wrapper.group(0)
                assert " hidden" not in status_wrapper.group(0)
                connection_chip = re.search(
                    r"<small[^>]*data-file-run-connection-chip[^>]*>",
                    file_run_page.text,
                )
                assert connection_chip is not None
                assert 'aria-hidden="true"' in connection_chip.group(0)
                assert " hidden" in connection_chip.group(0)
                assert messages("ko")["file_run.connection_offline"] in file_run_page.text
                assert (
                    '<span class="sr-only" '
                    "data-file-run-connection-announcer></span>"
                    in file_run_page.text
                )

            assert (await client.post(f"/file-runs/{run_id}/stop")).status_code == 403
            stopped = await client.post(
                f"/file-runs/{run_id}/stop",
                data={"_csrf": settings.csrf_token, "return_to": "editor"},
                follow_redirects=False,
            )
            assert stopped.status_code == 303
            after_stop = await client.get(f"/api/file-runs/{run_id}/status")
            assert after_stop.json()["needs_force"] is True

            assert (await client.post(f"/file-runs/{run_id}/kill")).status_code == 403
            killed = await client.post(
                f"/file-runs/{run_id}/kill",
                data={"_csrf": settings.csrf_token, "return_to": "editor"},
                follow_redirects=False,
            )
            assert killed.status_code == 303
            final = await client.get(f"/api/file-runs/{run_id}/status")
            assert final.json()["state"] == "stopped"

        events = app.state.store.list_activity_events()
        assert [event["kind"] for event in events] == ["file_run.stopped"]
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", str(workspace["tmux_session"])],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_missing_and_nonempty_paths_return_localized_errors(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    nonempty = project / "not-empty"
    nonempty.mkdir(parents=True)
    (nonempty / "child.txt").write_text("keep\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        missing = await client.get(f"/w/{workspace['id']}/files?path=gone")
        assert missing.status_code == 404
        assert "파일 또는 폴더가 더 이상 존재하지 않습니다" in missing.text

        deleted = await client.post(
            f"/w/{workspace['id']}/files/delete",
            data={"_csrf": settings.csrf_token, "path": "not-empty"},
            follow_redirects=False,
        )
        assert deleted.status_code == 303
        error_page = await client.get(deleted.headers["location"])
        assert error_page.status_code == 200
        assert "폴더가 비어 있지 않아 삭제할 수 없습니다" in error_page.text


@pytest.mark.asyncio
async def test_remote_recent_keeps_last_successful_results_on_refresh_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    workspace = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/project", "remote-project"
    )
    terminal = app.state.store.create_terminal(workspace["id"], "shell", "@qa")
    recent_scan = RecentFiles(
        entries=[
            FileEntry(
                name="result.csv",
                relative_path="output/result.csv",
                is_dir=False,
                size=123,
                mtime_ns=1_800_000_000_000_000_000,
            )
        ],
        scanned_files=1,
        truncated=False,
    )
    monkeypatch.setattr(app.state.ssh, "recent_files", lambda workspace: recent_scan)
    monkeypatch.setattr(
        app.state.ssh,
        "ensure_workspace",
        lambda workspace: [app.state.store.get_terminal(terminal["id"])],
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        first = await client.get(f"/w/{workspace['id']}/recent")
        assert first.status_code == 200
        assert "result.csv" in first.text

        def fail_recent(workspace: dict[str, object]) -> RecentFiles:
            raise SSHBackendError(
                "SSH connection refused",
                locale_key="ssh.backend.refused",
                locale_values={"host": "127.0.0.1", "port": 22},
            )

        def fail_terminals(workspace: dict[str, object]) -> list[dict[str, object]]:
            raise SSHBackendError(
                "SSH connection refused",
                locale_key="ssh.backend.refused",
                locale_values={"host": "127.0.0.1", "port": 22},
            )

        monkeypatch.setattr(app.state.ssh, "recent_files", fail_recent)
        monkeypatch.setattr(app.state.ssh, "ensure_workspace", fail_terminals)
        stale = await client.get(f"/w/{workspace['id']}/recent")

    assert stale.status_code == 200
    assert "result.csv" in stale.text
    assert "원격 상태를 새로 고치지 못했습니다" in stale.text
    assert "SSH 연결이 거부되었습니다" in stale.text
    assert "shell" in stale.text


@pytest.mark.asyncio
async def test_remote_terminal_page_stays_available_while_ssh_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    workspace = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/project", "remote-project"
    )
    terminal = app.state.store.create_terminal(workspace["id"], "shell", "@qa")

    def fail_terminals(workspace: dict[str, object]) -> list[dict[str, object]]:
        raise SSHBackendError(
            "SSH connection refused",
            locale_key="ssh.backend.refused",
            locale_values={"host": "127.0.0.1", "port": 22},
        )

    monkeypatch.setattr(app.state.ssh, "ensure_workspace", fail_terminals)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.get(f"/w/{workspace['id']}/terminal")
        monkeypatch.setattr(app.state.ssh, "ensure_workspace", lambda _: [terminal])
        unrelated = await client.get(
            f"/w/{workspace['id']}/terminal", params={"error": "Command could not be saved"}
        )

    assert response.status_code == 200
    assert "shell" in response.text
    assert str(terminal["id"]) in response.text
    assert "SSH 연결이 거부되었습니다" in response.text
    assert "data-terminal-connection-error" in response.text
    assert "Command could not be saved" in unrelated.text
    assert "data-terminal-connection-error" not in unrelated.text
    assert "QA server" in response.text
    assert "원격 작업공간" in response.text
    assert "로컬 전용" not in response.text


@pytest.mark.asyncio
async def test_persisted_ssh_error_renders_in_current_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="password",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    app.state.ssh.save_password(str(computer["id"]), "remote-password")

    def fail_password(computer: dict[str, object], password: str):
        raise SSHBackendError(
            "SSH password authentication failed",
            locale_key="ssh.backend.password_auth",
        )

    monkeypatch.setattr(app.state.ssh, "_connect_password", fail_password)
    with pytest.raises(SSHBackendError):
        app.state.ssh.test_connection(computer)
    stored = app.state.store.get_computer(str(computer["id"]))
    assert str(stored["last_error"]).startswith("termroom-i18n:")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        korean = await client.get(f"/computers/{computer['id']}")
        assert "SSH 비밀번호 인증에 실패했습니다" in korean.text
        await client.get("/locale/en", params={"next": f"/computers/{computer['id']}"})
        english = await client.get(f"/computers/{computer['id']}")
        assert "SSH password authentication failed" in english.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_key", "english_error", "korean_error"),
    [
        (
            "ssh.backend.tmux_missing",
            "tmux was not found",
            "원격 계정의 login 환경에서 tmux를 찾지 못했습니다",
        ),
        (
            "ssh.backend.bash_missing",
            "An executable /bin/bash is required",
            "원격 컴퓨터에서 실행 가능한 /bin/bash가 필요합니다",
        ),
    ],
)
async def test_ssh_prerequisite_retry_preserves_last_success_until_check_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_key: str,
    english_error: str,
    korean_error: str,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    computer_id = str(computer["id"])
    app.state.store.update_computer_connection(computer_id)
    last_seen = app.state.store.get_computer(computer_id)["last_seen_at"]
    failing = True

    monkeypatch.setattr(
        app.state.ssh,
        "_connect",
        lambda _computer, *, record_connection=True: object(),
    )

    def connection_info(
        _client: object, _computer: object, **_kwargs: object
    ) -> dict[str, str]:
        if failing:
            raise SSHBackendError(
                "Remote prerequisite is missing",
                locale_key=error_key,
            )
        return {"shell": "/bin/zsh", "tmux": "tmux 3.6"}

    monkeypatch.setattr(app.state.ssh, "_connection_info", connection_info)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        client.cookies.set("termroom_locale", "en")
        before = await client.get(f"/computers/{computer_id}")
        assert "Available" in before.text
        last_success = "2000-01-01T00:00:00+00:00"
        with app.state.store.connect() as db:
            db.execute(
                "UPDATE computers SET last_connected_at = ? WHERE id = ?",
                (last_success, computer_id),
            )

        for _ in range(2):
            failed = await client.post(
                f"/computers/{computer_id}/test",
                data={"_csrf": settings.csrf_token},
                follow_redirects=True,
            )
            assert 'state-chip remote unavailable' in failed.text
            assert english_error in failed.text
            assert "Test connection again" in failed.text
            assert "Last successful contact" in failed.text
            assert "SSH + /bin/bash + tmux" in failed.text
        failed_record = app.state.store.get_computer(computer_id)
        assert failed_record is not None
        assert failed_record["last_connected_at"] == last_success
        assert failed_record["last_seen_at"] == last_seen
        assert str(failed_record["last_error"]).startswith("termroom-i18n:")
        with app.state.store.connect() as db:
            assert db.execute("SELECT count(*) FROM workspaces").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM terminals").fetchone()[0] == 0
        client.cookies.set("termroom_locale", "ko")
        korean = await client.get(f"/computers/{computer_id}")
        assert korean_error in korean.text
        client.cookies.set("termroom_locale", "en")

        failing = False
        recovered = await client.post(
            f"/computers/{computer_id}/test",
            data={"_csrf": settings.csrf_token},
            follow_redirects=True,
        )

    recovered_record = app.state.store.get_computer(computer_id)
    assert recovered_record is not None
    assert recovered_record["last_connected_at"] != last_success
    assert recovered_record["last_error"] is None
    assert 'state-chip remote available' in recovered.text
    assert "Connection verified" in recovered.text


@pytest.mark.asyncio
async def test_ssh_password_update_verifies_before_replacing_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="password",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    computer_id = str(computer["id"])
    app.state.ssh.save_password(computer_id, "old-password")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    def reject_password(computer: dict[str, object], password: str):
        raise SSHBackendError(
            "SSH password authentication failed",
            locale_key="ssh.backend.password_auth",
        )

    monkeypatch.setattr(app.state.ssh, "test_password_connection", reject_password)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        failed = await client.post(
            f"/computers/{computer_id}/password",
            data={"_csrf": settings.csrf_token, "password": "wrong-password"},
            follow_redirects=False,
        )
        assert failed.status_code == 303
        assert app.state.ssh._stored_password(computer) == "old-password"

        monkeypatch.setattr(
            app.state.ssh,
            "test_password_connection",
            lambda computer, password: {"tmux": "tmux 3", "shell": "/bin/sh"},
        )
        updated = await client.post(
            f"/computers/{computer_id}/password",
            data={"_csrf": settings.csrf_token, "password": "new-password"},
            follow_redirects=False,
        )
        assert updated.status_code == 303
        assert "password_updated=1" in updated.headers["location"]
        assert app.state.ssh._stored_password(computer) == "new-password"
        detail = await client.get(updated.headers["location"])
        assert "SSH 비밀번호를 변경했습니다" in detail.text


@pytest.mark.asyncio
async def test_terminal_management_routes_rename_and_replace_last_terminal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await _login(client)
            renamed = await client.post(
                f"/w/{workspace['id']}/terminals/{terminal['id']}",
                data={
                    "_csrf": settings.csrf_token,
                    "action": "rename",
                    "name": "worker one",
                },
                follow_redirects=False,
            )
            assert renamed.status_code == 303
            assert app.state.store.get_terminal(terminal["id"])["name"] == "worker-one"

            closed = await client.post(
                f"/w/{workspace['id']}/terminals/{terminal['id']}",
                data={"_csrf": settings.csrf_token, "action": "delete"},
                follow_redirects=False,
            )
            assert closed.status_code == 303
            assert app.state.store.get_terminal(terminal["id"]) is None
            assert len(app.state.store.list_terminals(workspace["id"])) == 1
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", workspace["tmux_session"]],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_command_history_can_be_cleared_from_workspace(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    terminal = app.state.terminals.ensure_workspace(workspace)[0]
    app.state.store.add_command(workspace["id"], terminal["id"], "echo secret-ish")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            response = await client.post(
                f"/w/{workspace['id']}/commands/clear",
                data={"_csrf": settings.csrf_token, "terminal": terminal["id"]},
                follow_redirects=False,
            )

        assert response.status_code == 303
        assert terminal["id"] in response.headers["location"]
        assert app.state.store.list_commands(workspace["id"]) == []
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", workspace["tmux_session"]],
            check=False,
            capture_output=True,
        )


@pytest.mark.asyncio
async def test_remove_ssh_computer_cleans_termroom_registration_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="password",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    workspace = app.state.workspaces.open_remote(
        str(computer["id"]), "/srv/project", "remote-project"
    )
    terminal = app.state.store.create_terminal(workspace["id"], "shell", "@qa")
    app.state.store.add_command(workspace["id"], terminal["id"], "echo keep-remote-running")
    app.state.ssh.save_password(str(computer["id"]), "remote-password")
    app.state.ssh.remember_host_key(computer)
    credential = settings.state_dir / "credentials" / str(computer["id"])
    assert credential.is_file()
    assert f"termroom-{computer['id']} " in app.state.ssh.known_hosts_path.read_text()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/computers/{computer['id']}/delete",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/open?computer_removed=1"
        home = await client.get(response.headers["location"])
        assert "SSH 컴퓨터 등록을 삭제했습니다" in home.text
        assert "이 컴퓨터" in home.text

    assert app.state.store.get_computer(str(computer["id"])) is None
    assert app.state.store.get_workspace(str(workspace["id"])) is None
    assert app.state.store.get_terminal(str(terminal["id"])) is None
    assert not credential.exists()
    assert f"termroom-{computer['id']} " not in app.state.ssh.known_hosts_path.read_text()


@pytest.mark.asyncio
async def test_remove_ssh_computer_keeps_credentials_when_remote_run_exists(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
        default_locale="ko",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Busy GPU",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="",
        auth_kind="password",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    run_id = str(uuid.uuid4())
    app.state.store.create_remote_run(
        {
            "id": run_id,
            "source_kind": "archive",
            "archive_format": "zip",
            "source_workspace_id": None,
            "source_path": None,
            "source_label": "source.zip",
            "source_url": None,
            "source_options_json": '{"archive_name":"source.zip","policy":1}',
            "source_revision": None,
            "source_size": None,
            "target_computer_id": str(computer["id"]),
            "command": "python main.py",
            "run_base": "/home/qa/.cache/termroom/runs",
            "workspace_id": None,
            "state": "preparing",
            "phase": "waiting_upload",
            "created_at": "2026-08-09T00:00:00+00:00",
        }
    )
    app.state.ssh.save_password(str(computer["id"]), "keep-this-password")
    credential = settings.state_dir / "credentials" / str(computer["id"])
    assert credential.is_file()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/computers/{computer['id']}/delete",
            data={"_csrf": settings.csrf_token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"].startswith(f"/computers/{computer['id']}?")

    assert app.state.store.get_computer(str(computer["id"])) is not None
    assert app.state.store.get_remote_run(run_id) is not None
    assert credential.is_file()


@pytest.mark.asyncio
async def test_ssh_probe_accepts_openssh_proxy_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(root, state_dir=tmp_path / "state", access_token="test-token")
    app = create_app(settings)
    target = {
        "ssh_alias": "gpu",
        "host": "10.0.0.8",
        "port": 22,
        "username": "runner",
        "identity_file": "",
        "proxycommand": "nc %h %p",
        "proxyjump": "",
    }
    monkeypatch.setattr(app.state.ssh, "resolve_target", lambda value: dict(target))
    seen: list[dict[str, object]] = []

    def probe(resolved: dict[str, object]) -> dict[str, str]:
        seen.append(dict(resolved))
        return {
            "host_key_type": "ssh-ed25519",
            "host_key_data": "AAAATESTKEY",
            "host_fingerprint": "SHA256:test",
        }

    monkeypatch.setattr(app.state.ssh, "probe_target_host_key", probe)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            "/computers/probe",
            data={
                "_csrf": settings.csrf_token,
                "target": "gpu",
                "username": "",
                "port": "",
                "auth_mode": "existing",
            },
        )

    assert response.status_code == 200
    assert seen and seen[0]["proxycommand"] == "nc %h %p"
    assert response.json()["host"] == "10.0.0.8"


@pytest.mark.asyncio
async def test_failed_ssh_computer_registration_rolls_back_local_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    ssh = app.state.ssh
    monkeypatch.setattr(
        ssh,
        "ensure_managed_key",
        lambda: {"private_key": "/tmp/termroom-test-key", "public_key": "ssh-ed25519 AAAA test"},
    )
    monkeypatch.setattr(
        ssh,
        "resolve_target",
        lambda value: {
            "ssh_alias": value,
            "host": "example.test",
            "port": 22,
            "username": "qa",
            "identity_file": "",
            "proxycommand": "",
        },
    )
    host_key = {
        "host_key_type": "ssh-ed25519",
        "host_key_data": "AAAATESTKEY",
        "host_fingerprint": "SHA256:test",
    }
    monkeypatch.setattr(ssh, "probe_target_host_key", lambda target: host_key)
    monkeypatch.setattr(
        ssh,
        "test_connection",
        lambda computer: {"tmux": "tmux 3", "shell": "/bin/sh"},
    )

    def fail_known_hosts(computer: dict[str, object]) -> None:
        raise OSError("known_hosts is not writable")

    monkeypatch.setattr(ssh, "remember_host_key", fail_known_hosts)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            "/computers",
            data={
                "_csrf": settings.csrf_token,
                "target": "example.test",
                "username": "qa",
                "port": "22",
                "name": "QA",
                "auth_mode": "key",
                "host_key_type": host_key["host_key_type"],
                "host_key_data": host_key["host_key_data"],
                "host_fingerprint": host_key["host_fingerprint"],
                "confirm_fingerprint": "1",
            },
        )

    assert response.status_code == 400
    assert app.state.store.list_computers() == []
    credentials = settings.state_dir / "credentials"
    assert not credentials.exists() or not list(credentials.iterdir())


@pytest.mark.asyncio
async def test_ssh_password_setup_page_does_not_require_ssh_keygen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    real_which = __import__("shutil").which

    def without_keygen(command: str):  # type: ignore[no-untyped-def]
        if command == "ssh-keygen":
            return None
        return real_which(command)

    monkeypatch.setattr("termroom.ssh_backend.shutil.which", without_keygen)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.get("/computers/new")

    assert response.status_code == 200
    assert 'href="/open"' in response.text
    assert 'name="auth_mode" value="password" checked' in response.text
    assert 'name="auth_mode" value="key"' in response.text
    assert 'value="key"  disabled' in response.text
    assert "ssh-keygen이 필요합니다" in response.text


@pytest.mark.asyncio
async def test_failed_remote_workspace_start_rolls_back_new_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="QA server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="qa",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    monkeypatch.setattr(
        app.state.ssh,
        "validate_workspace_path",
        lambda computer, path: "/srv/project",
    )

    def fail_tmux(workspace: dict[str, object]) -> list[dict[str, object]]:
        raise SSHBackendError("remote tmux failed")

    monkeypatch.setattr(app.state.ssh, "ensure_workspace", fail_tmux)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        response = await client.post(
            f"/computers/{computer['id']}/workspaces",
            data={
                "_csrf": settings.csrf_token,
                "path": "/srv/project",
                "display_name": "project",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert app.state.store.list_workspaces_for_computer(str(computer["id"])) == []


@pytest.mark.asyncio
async def test_file_browser_hides_dependency_noise_but_keeps_useful_dotfiles(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    (project / ".venv").mkdir()
    (project / "__pycache__").mkdir()
    (project / ".note.txt.swp").write_text("swap", encoding="utf-8")
    (project / ".env").write_text("EXAMPLE=1\n", encoding="utf-8")
    settings = Settings.create(
        root,
        state_dir=project / ".termroom-state",
        access_token="test-token",
    )
    app = create_app(settings)
    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        default_view = await client.get(f"/w/{workspace['id']}/files")
        noisy_view = await client.get(f"/w/{workspace['id']}/files?noise=1")

        assert ".env" in default_view.text
        assert ".venv" not in default_view.text
        assert "__pycache__" not in default_view.text
        assert ".note.txt.swp" not in default_view.text
        assert ".termroom-state" not in default_view.text
        assert ".venv" in noisy_view.text
        assert "__pycache__" in noisy_view.text
        assert ".note.txt.swp" in noisy_view.text
        assert ".termroom-state" not in noisy_view.text


@pytest.mark.asyncio
async def test_internal_config_is_not_addressable_through_file_routes(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    state = root / ".termroom-state"
    settings = Settings.create(root, state_dir=state, access_token="test-token")
    app = create_app(settings)
    workspace = app.state.workspaces.open(".")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        for path in (
            ".termroom-state",
            ".termroom-state/access-token",
            ".termroom-state/ssh/id_ed25519",
        ):
            response = await client.get(
                f"/w/{workspace['id']}/view/{quote(path, safe='/')}",
                headers={"Accept": "text/html"},
            )
            assert response.status_code == 403
            assert "내부 설정 파일은 파일 화면에서 열 수 없습니다" in response.text

        download = await client.get(
            f"/w/{workspace['id']}/download/.termroom-state/access-token"
        )
        assert download.status_code == 403

        upload = await client.post(
            f"/w/{workspace['id']}/files/upload-stream",
            params={
                "parent": ".termroom-state",
                "filename": "injected.txt",
                "overwrite": "false",
            },
            headers={"X-Termroom-CSRF": settings.csrf_token},
            content=b"blocked\n",
        )
        assert upload.status_code == 403
        assert not (state / "injected.txt").exists()


@pytest.mark.asyncio
async def test_remote_connection_status_is_shared_actionable_and_current(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    computer = app.state.store.create_computer(
        name="Build server",
        ssh_alias="",
        host="127.0.0.1",
        port=22,
        username="builder",
        identity_file="/tmp/key",
        auth_kind="key",
        host_key_type="ssh-ed25519",
        host_key_data="AAAATESTKEY",
        host_fingerprint="SHA256:test",
    )
    computer_id = str(computer["id"])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        client.cookies.set("termroom_locale", "en")
        unchecked = await client.get("/open")
        detail = await client.get(f"/computers/{computer_id}")

        app.state.store.update_computer_connection(computer_id)
        available = await client.get(f"/open/{computer_id}")

        with app.state.store.connect() as db:
            stale_time = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(
                timespec="seconds"
            )
            db.execute(
                "UPDATE computers SET last_connected_at = ? WHERE id = ?",
                (stale_time, computer_id),
            )
        stale = await client.get(f"/open/{computer_id}")

        app.state.store.update_computer_connection(computer_id, error="connection refused")
        unavailable = await client.get(f"/computers/{computer_id}")
        script = await client.get(f"/static/app.js?v={_static_asset_hash('app.js')}")

    assert 'state-chip remote unchecked' in unchecked.text
    assert "Not checked yet" in unchecked.text
    assert "data-remote-connection-view" in detail.text
    assert "data-remote-connection-check" in detail.text
    assert 'data-remote-connecting-label="Connecting…"' in detail.text
    assert 'state-chip remote available' in available.text
    assert "Last successful contact" in available.text
    assert 'state-chip remote unchecked' in stale.text
    assert "Last successful contact" in stale.text
    assert 'state-chip remote unavailable' in unavailable.text
    assert "Unavailable" in unavailable.text
    assert 'querySelectorAll("[data-remote-connection-check]")' in script.text
    assert 'status.classList.add("connecting")' in script.text


@pytest.mark.asyncio
async def test_settings_menu_exposes_click_only_pwa_install_guidance(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        korean_page = await client.get("/")
        client.cookies.set("termroom_locale", "en")
        english_page = await client.get("/")
        script = await client.get(f"/static/app.js?v={_static_asset_hash('app.js')}")

    assert korean_page.status_code == 200
    assert korean_page.text.count("data-pwa-install-action") == 1
    assert "Termroom 설치" in korean_page.text
    assert messages("ko")["app.install_edge"] == (
        "브라우저 메뉴에서 앱 → 이 사이트를 앱으로 설치를 선택하세요."
    )
    assert "data-pwa-install-help" in korean_page.text
    assert 'role="status"' in korean_page.text
    assert 'aria-live="polite"' in korean_page.text
    assert "beforeinstallprompt" not in korean_page.text
    assert f'/static/app.js?v={_static_asset_hash("app.js")}' in korean_page.text

    assert english_page.status_code == 200
    assert "Install Termroom" in english_page.text
    assert messages("en")["app.install_edge"] == (
        "Open the browser menu, then choose Apps → Install this site as an app."
    )

    assert script.status_code == 200
    source = script.text
    click_handler = source.index('action.addEventListener("click"')
    prompt_call = source.index("await installPrompt.prompt()")
    prompt_event = source.index('window.addEventListener("beforeinstallprompt"')
    assert click_handler < prompt_call < prompt_event
    assert source.count("installPrompt.prompt()") == 1
    assert "event.preventDefault()" in source[prompt_event:]
    assert 'window.addEventListener("appinstalled"' in source
    assert 'window.matchMedia?.("(display-mode: standalone)")' in source
    assert "navigator.standalone === true" in source
    assert "window.isSecureContext" in source
    assert 'showInstallHelp("app.install_insecure")' in source
    assert 'return "app.install_ios"' in source
    assert 'return "app.install_edge"' in source
    assert 'return "app.install_browser"' in source


@pytest.mark.asyncio
async def test_pwa_public_contract_does_not_cache_workspace_pages(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        worker = await client.get("/sw.js")
        manifest = await client.get("/static/manifest.webmanifest")
        icons = {
            size: await client.get(
                f"/icons/termroom-{size}.png?v={PWA_ICON_VERSION}"
            )
            for size in (180, 192, 512)
        }
        unversioned_icon = await client.get("/icons/termroom-192.png")
        wrong_version_icon = await client.get("/icons/termroom-192.png?v=stale")
        missing_icon = await client.get("/icons/termroom-256.png")
        unauthorized_home = await client.get("/")

        assert worker.status_code == 200
        assert worker.headers["service-worker-allowed"] == "/"
        assert worker.headers["cache-control"] == "no-cache"
        assert "caches.open" not in worker.text
        assert manifest.status_code == 200
        assert manifest.headers["cache-control"] == "no-cache"
        manifest_payload = manifest.json()
        assert manifest_payload["name"] == "Termroom"
        assert manifest_payload["short_name"] == "Termroom"
        png_icons = {
            (icon["src"], icon["sizes"], icon["type"], icon["purpose"])
            for icon in manifest_payload["icons"]
            if icon["type"] == "image/png"
        }
        assert (
            f"/icons/termroom-192.png?v={PWA_ICON_VERSION}",
            "192x192",
            "image/png",
            "any",
        ) in png_icons
        assert (
            f"/icons/termroom-512.png?v={PWA_ICON_VERSION}",
            "512x512",
            "image/png",
            "any maskable",
        ) in png_icons
        for size, icon in icons.items():
            assert icon.status_code == 200
            assert icon.headers["content-type"] == "image/png"
            assert icon.headers["cache-control"] == (
                "public, max-age=31536000, immutable"
            )
            assert icon.headers["etag"].startswith('"')
            assert not icon.headers["etag"].startswith('W/"')
            assert icon.content.startswith(b"\x89PNG\r\n\x1a\n")
            assert int.from_bytes(icon.content[16:20], "big") == size
            assert int.from_bytes(icon.content[20:24], "big") == size
            assert icon.content[24] == 8
            assert icon.content[25] == 2
        icon_not_modified = await client.get(
            f"/icons/termroom-192.png?v={PWA_ICON_VERSION}",
            headers={"If-None-Match": icons[192].headers["etag"]},
        )
        assert icon_not_modified.status_code == 304
        assert icon_not_modified.headers["etag"] == icons[192].headers["etag"]
        assert icon_not_modified.headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )
        assert unversioned_icon.headers["cache-control"] == "no-cache"
        assert wrong_version_icon.headers["cache-control"] == "no-cache"
        assert unversioned_icon.headers["etag"] == icons[192].headers["etag"]
        assert wrong_version_icon.headers["etag"] == icons[192].headers["etag"]
        assert missing_icon.status_code == 404
        assert unauthorized_home.status_code == 401
        assert (
            '<link rel="icon" type="image/svg+xml" '
            'href="/static/termroom-icon.svg">'
        ) in unauthorized_home.text
        assert (
            '<link rel="apple-touch-icon" sizes="180x180" '
            f'href="/icons/termroom-180.png?v={PWA_ICON_VERSION}">'
        ) in unauthorized_home.text
        assert '<link rel="manifest" href="/static/manifest.webmanifest?v=4">' in (
            unauthorized_home.text
        )


@pytest.mark.asyncio
async def test_pwa_icon_generation_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    calling_thread = threading.get_ident()
    worker_threads: list[int] = []

    def generate_icon(size: int) -> bytes:
        assert size == 512
        worker_threads.append(threading.get_ident())
        return b"test-png"

    monkeypatch.setattr("termroom.app.termroom_png_icon", generate_icon)
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            f"/icons/termroom-512.png?v={PWA_ICON_VERSION}"
        )

    assert response.status_code == 200
    assert response.content == b"test-png"
    assert worker_threads and worker_threads[0] != calling_thread


@pytest.mark.asyncio
async def test_dynamic_text_compression_skips_downloads_and_ranges(tmp_path: Path) -> None:
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    payload = ("dynamic compression\n" * 400).encode()
    (project / "payload.txt").write_bytes(payload)
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    app = create_app(settings)

    @app.get("/etagged-text")
    async def etagged_text() -> PlainTextResponse:
        return PlainTextResponse(
            "validator-safe\n" * 400,
            headers={"ETag": '"validator-safe"'},
        )

    workspace = app.state.workspaces.open("project")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        identity = await client.get(
            f"/w/{workspace['id']}/files",
            headers={"Accept-Encoding": "identity"},
        )
        async with client.stream(
            "GET",
            f"/w/{workspace['id']}/files",
            headers={"Accept-Encoding": "gzip"},
        ) as compressed:
            raw = b"".join([chunk async for chunk in compressed.aiter_raw()])
            assert compressed.status_code == 200
            assert compressed.headers["content-encoding"] == "gzip"
            assert "accept-encoding" in compressed.headers["vary"].casefold()
            normalized_compressed = re.sub(
                rb'nonce="[A-Za-z0-9_-]+"',
                b'nonce="<nonce>"',
                gzip.decompress(raw),
            )
            normalized_identity = re.sub(
                rb'nonce="[A-Za-z0-9_-]+"',
                b'nonce="<nonce>"',
                identity.content,
            )
            assert normalized_compressed == normalized_identity

        disabled = await client.get(
            f"/w/{workspace['id']}/files",
            headers={"Accept-Encoding": "gzip;q=0, *;q=1"},
        )
        download = await client.get(
            f"/w/{workspace['id']}/download/payload.txt",
            headers={"Accept-Encoding": "gzip"},
        )
        ranged = await client.get(
            f"/w/{workspace['id']}/download/payload.txt",
            headers={"Accept-Encoding": "gzip", "Range": "bytes=0-31"},
        )
        etagged = await client.get(
            "/etagged-text",
            headers={"Accept-Encoding": "gzip"},
        )

    assert "content-encoding" not in identity.headers
    assert "accept-encoding" in identity.headers["vary"].casefold()
    assert "content-encoding" not in disabled.headers
    assert download.content == payload
    assert "content-encoding" not in download.headers
    assert ranged.status_code == 206
    assert ranged.content == payload[:32]
    assert "content-encoding" not in ranged.headers
    assert etagged.headers["etag"] == '"validator-safe"'
    assert "content-encoding" not in etagged.headers
    assert "accept-encoding" not in etagged.headers.get("vary", "").casefold()


@pytest.mark.asyncio
async def test_static_assets_use_selective_compression_and_versioned_cache(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings.create(
        root,
        state_dir=tmp_path / "state",
        access_token="test-token",
    )
    transport = httpx.ASGITransport(app=create_app(settings), raise_app_exceptions=False)
    app_css_url = f"/static/app.css?v={_static_asset_hash('app.css')}"
    app_js_url = f"/static/app.js?v={_static_asset_hash('app.js')}"

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        async with client.stream(
            "GET",
            app_css_url,
            headers={"Accept-Encoding": "gzip"},
        ) as compressed:
            raw_content = b"".join([chunk async for chunk in compressed.aiter_raw()])
            gzip_etag = compressed.headers["etag"]
            assert compressed.status_code == 200
            assert compressed.headers["content-encoding"] == "gzip"
            assert "accept-encoding" in compressed.headers["vary"].casefold()
            assert compressed.headers["cache-control"] == (
                "public, max-age=31536000, immutable"
            )
            assert gzip.decompress(raw_content) == (PACKAGE_ROOT / "static/app.css").read_bytes()

        identity = await client.get(
            app_css_url,
            headers={"Accept-Encoding": "identity"},
        )
        gzip_disabled = await client.get(
            app_css_url,
            headers={"Accept-Encoding": "gzip;q=0, *;q=1"},
        )
        gzip_not_modified = await client.get(
            app_css_url,
            headers={"Accept-Encoding": "gzip", "If-None-Match": gzip_etag},
        )
        identity_not_modified = await client.get(
            app_css_url,
            headers={"Accept-Encoding": "identity", "If-None-Match": identity.headers["etag"]},
        )
        cross_encoding_validator = await client.get(
            app_css_url,
            headers={"Accept-Encoding": "identity", "If-None-Match": gzip_etag},
        )
        head = await client.head(
            app_css_url,
            headers={"Accept-Encoding": "gzip"},
        )
        unversioned = await client.get(
            "/static/app.css", headers={"Accept-Encoding": "identity"}
        )
        ranged = await client.get(
            app_js_url,
            headers={"Accept-Encoding": "gzip", "Range": "bytes=0-31"},
        )
        font_filename = TERMINAL_FONT_ASSETS["core_hangul"]["filename"]
        font = await client.get(
            f"/static/vendor/{font_filename}?v=3.5.0.1",
            headers={"Accept-Encoding": "gzip"},
        )
        manifest = await client.get("/static/manifest.webmanifest?v=3")
        static_worker = await client.get("/static/sw.js?v=1")
        missing = await client.get("/static/missing.js?v=1")
        private_page = await client.get("/", headers={"Accept-Encoding": "gzip"})

        assert identity.headers["etag"] != gzip_etag
        assert "accept-encoding" in identity.headers["vary"].casefold()
        assert "content-encoding" not in gzip_disabled.headers
        assert gzip_disabled.headers["etag"] == identity.headers["etag"]
        assert gzip_disabled.content == identity.content
        assert gzip_not_modified.status_code == 304
        assert gzip_not_modified.headers["etag"] == gzip_etag
        assert "accept-encoding" in gzip_not_modified.headers["vary"].casefold()
        assert gzip_not_modified.headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )
        assert identity_not_modified.status_code == 304
        assert "accept-encoding" in identity_not_modified.headers["vary"].casefold()
        assert cross_encoding_validator.status_code == 200
        assert head.status_code == 200
        assert head.headers["etag"] == identity.headers["etag"]
        assert "accept-encoding" in head.headers["vary"].casefold()
        assert "content-encoding" not in head.headers
        assert unversioned.headers["cache-control"] == "no-cache"
        assert ranged.status_code == 206
        assert "content-encoding" not in ranged.headers
        assert ranged.content == (PACKAGE_ROOT / "static/app.js").read_bytes()[:32]
        assert "content-encoding" not in font.headers
        assert manifest.headers["cache-control"] == "no-cache"
        assert static_worker.headers["cache-control"] == "no-cache"
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"
        assert private_page.status_code == 401
        assert private_page.headers["cache-control"] == "no-store"
        assert private_page.headers["content-encoding"] == "gzip"
        assert "accept-encoding" in private_page.headers["vary"].casefold()
