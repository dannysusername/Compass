"""specs/002-landing-page: signed-out visitors see what Compass is."""
import main


def test_signed_out_home_is_landing(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert "Drop in your syllabus" in r.text
    assert r.text.count('action="/guest/start"') == 2
    assert 'href="/login"' in r.text


def test_signed_in_home_is_classes(auth_client):
    r = auth_client.get("/")
    assert r.status_code == 200
    assert "Drop in your syllabus" not in r.text
    assert "Your courses" in r.text
