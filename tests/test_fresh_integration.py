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
    with patch("ema.fresh_integration.application_engine_key",return_value="operator-key-"+"k"*40):
        result=service.post("/v1/chat/context",json=ctx,headers=headers)
        assert result.json["allowed"]
        from ema.fresh_integration import digest
        assert result.json["billing_key_hash"]==digest("operator-key-"+"k"*40)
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
    with patch("ema.fresh_integration.build_opener") as opener,patch("ema.fresh_integration.application_engine_key",return_value="operator-key-"+"k"*40):
        response=opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value=b'{"ok":true}'
        result=app.test_cli_runner().invoke(args=["fresh_integration","pair","--code","a"*43])
        assert result.exit_code==0,result.output
        req=opener.return_value.open.call_args.args[0]
        assert req.full_url=="https://chat.freshcrackers.cz/v1/embed/pair"
        assert req.get_header("Authorization")=="Bearer "+"x"*48
        assert "x"*48 not in result.output
        assert req.get_header("X-fresh-engine-key")=="operator-key-"+"k"*40
        assert "k"*40 not in result.output


def test_fresh_key_link_rejects_unsolicited_callback(client):
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    assert client.get("/account/fresh-key/callback?state=x&fresh_key_code="+"a"*56).status_code==403


def test_every_eligible_local_user_opens_chat_without_mapping(client):
    app=client.application
    app.config.update(EMA_FRESH_CHAT_ENABLED=True,EMA_FRESH_CHAT_USER_IDS="",EMA_FRESH_CHAT_SECRET=SECRET,EMA_FRESH_CHAT_HOST_ORIGIN="https://ema.example.cz")
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    with patch("ema.fresh_integration.request_grant",return_value={"grant":"one"}):
        assert client.post("/chat/bootstrap",json={"nonce":"n"*32,"context":{"module":"home"}},headers={"X-CSRF-Token":csrf(client)}).status_code==200
    client.post("/logout",data={"csrf_token":csrf(client)})
    assert login(client,"bob@example.cz","b-password-12345").status_code==302
    with patch("ema.fresh_integration.request_grant",return_value={"grant":"two"}) as grant:
        assert client.post("/chat/bootstrap",json={"nonce":"n"*32,"context":{"module":"home"}},headers={"X-CSRF-Token":csrf(client)}).status_code==200
        assert grant.call_args.args[0]["external_user_id"]=="2"


def test_legacy_history_remains_exportable_but_not_writable(client):
    from ema.models import AssistantThread,AssistantTurn
    from sqlalchemy.orm import Session
    with Session(client.application.extensions["ema_engine"]) as db:
        t=AssistantThread(user_id=1,title="Archive")
        db.add(t);db.flush()
        db.add(AssistantTurn(user_id=1,thread_id=t.id,role="user",body="Archived text"))
        db.commit()
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    response=client.get("/chat/legacy-history")
    assert response.status_code==200 and "Archived text" in response.get_data(as_text=True)
    assert client.post("/assistant",data={"csrf_token":csrf(client),"body":"No"}).status_code==404
    client.post("/logout",data={"csrf_token":csrf(client)})
    assert login(client,"bob@example.cz","b-password-12345").status_code==302
    assert "Archived text" not in client.get("/chat/legacy-history").get_data(as_text=True)


def test_fresh_key_inventory_returns_only_actual_local_project_roles(client):
    from ema.models import Organization,Project
    from sqlalchemy.orm import Session
    app=client.application
    app.config.update(EMA_FRESH_WORK_SECRET=WORK,EMA_FRESH_CHAT_SECRET=SECRET)
    with Session(app.extensions["ema_engine"]) as db:
        other=Organization(name="Private company")
        db.add(other);db.flush()
        db.add(Project(organization_id=other.id,name="Private project"))
        db.commit()
    url="/v1/fresh-key/work"
    body={"external_user_id":1,"operation":"projects.inventory","arguments":{}}
    assert client.post(url,json=body,headers={"Authorization":"Bearer "+SECRET}).status_code==403
    headers={"Authorization":"Bearer "+WORK}
    result=client.post(url,json=body,headers=headers)
    assert result.status_code==200
    assert result.json["total"]==1
    assert result.json["items"]==[{"id":app.test_ids["project"],"name":"Obchodní projekt","organization_name":"Fresh Crackers","role":"owner"}]
    guest=client.post(url,json=dict(body,external_user_id=2),headers=headers)
    assert guest.json["items"][0]["role"]=="viewer"
    assert guest.json["total"]==1
    assert client.post(url,json=dict(body,external_user_id=999),headers=headers).status_code==403
    assert client.post(url,json=dict(body,arguments={"offset":1}),headers=headers).json["items"]==[]


def test_central_fresh_key_connection_uses_authenticated_local_user(client):
    code="a"*56
    with patch("ema.fresh_integration.central_link") as link:
        response=client.get("/account/fresh-key/central?code="+code)
        assert response.status_code==303
        assert response.headers["Referrer-Policy"]=="no-referrer"
        assert client.get("/account/fresh-key/central").status_code==303
        link.assert_not_called()
        assert login(client,"alice@example.cz","a-password-12345").status_code==303
        with patch("ema.web.reveal_connector_key",return_value="operator-key"):
            client.application.config.update(EMA_AI_ENGINE_API_KEY="operator-key",EMA_AI_ALLOWED_EMAILS="alice@example.cz")
            result=client.get("/account/fresh-key/central")
        assert result.status_code==303
        link.assert_called_once()
        assert link.call_args.args[2]=={"code":code,"external_user_id":"1","email":"alice@example.cz"}
        assert "notice=worker_connected" in result.headers["Location"]
        assert client.get("/account/fresh-key/central").status_code==400


def test_central_failure_has_safe_reason(client):
    from ema.fresh_integration import FreshKeyLinkError
    code="b"*56
    assert login(client,"alice@example.cz","a-password-12345").status_code==302
    client.application.config.update(EMA_AI_ENGINE_API_KEY="operator-key",EMA_AI_ALLOWED_EMAILS="alice@example.cz")
    client.get("/account/fresh-key/central?code="+code)
    with patch("ema.fresh_integration.central_link",side_effect=FreshKeyLinkError("service_mismatch")):
        result=client.get("/account/fresh-key/central")
    assert result.status_code==303 and "ema_error=service_mismatch" in result.headers["Location"]
