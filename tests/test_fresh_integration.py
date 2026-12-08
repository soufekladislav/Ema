import uuid
from unittest.mock import patch
from .test_web import client, login, csrf

SECRET="test-chat-"+"x"*40
WORK="test-work-"+"y"*40


def test_host_session_and_revocation(client):
    app=client.application
    app.config.update(EMA_FRESH_CHAT_ENABLED=True,EMA_FRESH_CHAT_USER_IDS="1",
        EMA_FRESH_CHAT_SECRET=SECRET,EMA_FRESH_CHAT_HOST_ORIGIN="https://ema.example.cz")
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    assert b'data-fresh-chat-host' in client.get("/").data
    assert b'data-ema-chat-drawer' not in client.get("/").data
    with patch("ema.fresh_integration.request_grant",return_value={"grant":"one-time"}) as grant:
        result=client.post("/chat/bootstrap",json={"nonce":"n"*32,"context":{"module":"home"}},headers={"X-CSRF-Token":csrf(client)})
        assert result.status_code==200
        payload=grant.call_args.args[0]
    ctx={k:payload[k] for k in ("app_code","external_user_id","host_session_ref","organization_id","project_id","module","resource_id")}
    service=app.test_client()
    headers={"Authorization":"Bearer "+SECRET}
    assert service.post("/v1/chat/context",json=ctx).status_code==403
    assert service.post("/v1/chat/context",json=ctx,headers=headers).json["allowed"]
    assert service.post("/v1/chat/context",json=dict(ctx,external_user_id="2"),headers=headers).status_code==403
    client.post("/logout",data={"csrf_token":csrf(client)})
    assert service.post("/v1/chat/context",json=ctx,headers=headers).status_code==403


def test_work_access_approval_and_replay(client):
    app=client.application
    app.config.update(EMA_FRESH_WORK_SECRET=WORK,EMA_FRESH_CHAT_SECRET=SECRET)
    headers={"Authorization":"Bearer "+WORK}
    ids=app.test_ids
    args={"organization_id":ids["org"],"project_id":ids["project"],"title":"Nový úkol"}
    body={"external_user_id":1,"operation":"tasks.create","arguments":args,
          "request_id":str(uuid.uuid4()),"approved":True}
    url="/v1/fresh-key/work"
    assert client.post(url,json=body,headers={"Authorization":"Bearer "+SECRET}).status_code==403
    assert client.post(url,json=dict(body,approved=False),headers=headers).status_code==403
    assert client.post(url,json=dict(body,external_user_id=2),headers=headers).status_code==403
    first=client.post(url,json=body,headers=headers)
    assert first.status_code==200,first.json
    repeat=client.post(url,json=body,headers=headers)
    assert repeat.json["replayed"] and repeat.json["task"]["id"]==first.json["task"]["id"]
    listing=client.post(url,json={"external_user_id":2,"operation":"tasks.list","arguments":{}},headers=headers)
    assert listing.json["total"]==1
    assert client.post("/v1/fresh-key/account",json={"external_user_id":999},headers=headers).json["registered"] is False


def test_pair_cli(client):
    app=client.application
    app.config.update(EMA_FRESH_CHAT_SECRET="x"*48,EMA_FRESH_CHAT_HOST_ORIGIN="https://hub.freshcrackers.cz")
    with patch("ema.fresh_integration.build_opener") as opener:
        response=opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value=b'{"ok":true}'
        result=app.test_cli_runner().invoke(args=["fresh_integration","pair","--code","a"*43])
        assert result.exit_code==0,result.output
        req=opener.return_value.open.call_args.args[0]
        assert req.full_url=="https://chat.freshcrackers.cz/v1/embed/pair"
        assert req.get_header("Authorization")=="Bearer "+"x"*48
        assert "x"*48 not in result.output


def test_fresh_key_link_rejects_unsolicited_callback(client):
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    assert client.get("/account/fresh-key/callback?state=x&fresh_key_code="+"a"*56).status_code==403
