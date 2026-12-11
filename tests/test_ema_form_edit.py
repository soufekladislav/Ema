from sqlalchemy.orm import Session
from ema.models import Contact, Company
from tests.test_navigation import web_client, login, csrf

def test_crm_edit_returns_field_error_without_mutation(web_client):
    client=web_client
    login(client,"owner")
    org=client.application.ids["org"]
    with Session(client.application.extensions["ema_engine"]) as db:
        a=Contact(organization_id=org,name="Original",email="a@example.cz")
        b=Contact(organization_id=org,name="Other",email="b@example.cz")
        db.add_all([a,b]);db.flush();aid=a.id;db.commit()
    url=f"/org/{org}/contacts/{aid}/edit"
    headers={"X-Fresh-Form":"1"}
    draft={"csrf_token":csrf(client),"name":"Draft","phone":"123","email":"b@example.cz","company_id":""}
    res=client.post(url,data=draft,headers=headers)
    assert res.status_code==409 and res.json["field"]=="email" and not res.json["ok"]
    res=client.post(url,data={**draft,"email":"invalid"},headers=headers)
    assert res.status_code==422 and res.json["field"]=="email"
    res=client.post(url,data={**draft,"email":"valid@example.cz","company_id":"bad"},headers=headers)
    assert res.status_code==422 and res.json["field"]=="company_id"
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(Contact,aid).name=="Original"
    assert client.post(url,data={**draft,"csrf_token":"invalid"},headers=headers).status_code==400
    guest=client.application.test_client()
    login(guest,"guest")
    assert guest.post(url,data={**draft,"csrf_token":csrf(guest)},headers=headers).status_code==403
    res=client.post(url,data={**draft,"email":"valid@example.cz"},headers=headers)
    assert res.status_code==200 and res.json["ok"]
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(Contact,aid).name=="Draft"
    assert client.post(url,data={**draft,"email":"another@example.cz"}).status_code==302

def test_explicit_cancel_and_inline_crm_contract(web_client):
    client=web_client
    login(client,"owner")
    org=client.application.ids["org"]
    html=client.get(f"/org/{org}/clients").get_data(as_text=True)
    assert "ema-form-edit.js" in html
    assert "data-form-crm" in html and "data-form-cancel" in html
    assert 'data-form-status' in html
    for url in ("/account","/tasks",f"/project/{client.application.ids['project']}"):
        page=client.get(url)
        assert page.status_code==200
        assert b"data-form-cancel" in page.data
