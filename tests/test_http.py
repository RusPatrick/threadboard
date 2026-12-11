import httpx
import pytest

from threadboard.app import create_app

H = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def rpc(i, method, params=None):
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}


@pytest.mark.anyio
async def test_mcp_and_owner_api(tmp_path):
    app = create_app(str(tmp_path / "t.db"), "main", "sekret", "")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
            init = rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "t", "version": "1"}})
            assert (await c.post("/mcp", headers=H, json=init)).status_code == 401
            h = {**H, "authorization": "Bearer sekret"}
            assert (await c.post("/mcp", headers=h, json=init)).status_code == 200
            assert (await c.post("/mcp?key=sekret", headers=H, json=init)).status_code == 200

            async def call(name, **args):
                r = await c.post("/mcp", headers=h, json=rpc(2, "tools/call", {"name": name, "arguments": args}))
                res = r.json()["result"]
                assert "structuredContent" not in res or res["structuredContent"] is None
                return res["content"][0]["text"]

            out = await call("create_card", thread="t1", kind="task", title="Сервер доски", i_do_it=True, branch="feat/x")
            assert out.startswith("Создано: #1")
            assert "ОТКАЗ" in await call("report_for_review", card_id=1, thread="t1", was="a", now="b", checks=[])
            await call("report_for_review", card_id=1, thread="t1", was="не было", now="есть", checks=["открой"])
            assert "ждёт OK" in await call("overview")

            r = await c.post("/api/cards/1/action", json={"action": "ok"})
            assert r.status_code == 400 and "отметь" in r.json()["error"]
            await c.post("/api/cards/1/check", json={"index": 0, "done": True})
            assert (await c.post("/api/cards/1/action", json={"action": "ok"})).status_code == 200
            mine = await call("my_work", thread="t1")
            assert "[ok]" in mine
            state = (await c.get("/api/state")).json()
            assert state["cards"][0]["status"] == "done"


@pytest.mark.anyio
async def test_public_port_serves_only_mcp(tmp_path):
    with pytest.raises(SystemExit):
        create_app(str(tmp_path / "n.db"), "main", "", "", public_port=8788)
    app = create_app(str(tmp_path / "t.db"), "main", "sekret", "", public_port=8788)
    async with app.router.lifespan_context(app):
        t = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=t, base_url="http://x:8788") as pub:
            assert (await pub.get("/")).status_code == 404
            assert (await pub.get("/api/state")).status_code == 404
            assert (await pub.get("/health")).status_code == 200
            r = await pub.post("/mcp", headers={**H, "authorization": "Bearer sekret"}, json=rpc(1, "tools/list"))
            assert r.status_code == 200
        async with httpx.AsyncClient(transport=t, base_url="http://x:8787") as local:
            assert (await local.get("/api/state")).status_code == 200
