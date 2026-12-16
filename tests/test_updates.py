"""The status page's 'update available' notice (pmus/updates.py)."""

from pmus import updates
from pmus.http import HttpError


class FakeHttp:
    def __init__(self, body=None, err=None):
        self.body, self.err, self.urls = body, err, []

    def get_json(self, url):
        self.urls.append(url)
        if self.err:
            raise self.err
        return self.body


def test_update_available_when_github_is_newer(tmp_path):
    vf = tmp_path / "VERSION_COMMIT"
    vf.write_text("aaaaaaa1111\n", encoding="ascii")
    c = updates.UpdateChecker(FakeHttp({"sha": "bbbbbbb2222", "commit": {"message": "Strategy 24\n\nmore"}}),
                              vf, clock_fn=lambda: 5.0)
    c.check()
    st = c.status()
    assert st["available"] and st["installed"] == "aaaaaaa" and st["latest"] == "bbbbbbb"
    assert st["latest_message"] == "Strategy 24"
    assert "polymarket-us-beta" in c.http.urls[0]


def test_no_notice_when_current_or_unknown(tmp_path):
    vf = tmp_path / "VERSION_COMMIT"
    vf.write_text("bbbbbbb2222", encoding="ascii")
    c = updates.UpdateChecker(FakeHttp({"sha": "bbbbbbb2222"}), vf)
    c.check()
    assert not c.status()["available"]
    c = updates.UpdateChecker(FakeHttp({"sha": "bbbbbbb2222"}), tmp_path / "missing")
    c.check()
    assert not c.status()["available"]       # no installed version on record: say nothing
    c = updates.UpdateChecker(FakeHttp(err=HttpError("offline")), vf)
    c.check()
    assert not c.status()["available"] and "offline" in c.status()["error"]
