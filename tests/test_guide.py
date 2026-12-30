"""The step-by-step guide: in-app page, Word download, and a link from every migration step."""
import io

from docx import Document

from cpq2rca import user_guide
from cpq2rca.cli import SAMPLE
from cpq2rca.connectors.mock import FolderConnector
from cpq2rca.extract import extract
from cpq2rca.pipeline import analyse
from cpq2rca.web import app as webapp


def test_guide_page_word_file_and_step_links(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "JOBS", {})
    monkeypatch.delenv("CPQ2RCA_WEB_PASSWORD", raising=False)
    d = tmp_path / "runs" / "demo"
    extract(FolderConnector(SAMPLE), d)
    analyse(d)
    c = webapp.create_app(d.parent).test_client()
    page = c.get("/guide").get_data(as_text=True)
    assert "Step-by-step guide" in page and "<code>git pull</code>" in page and 'id="catalog"' in page
    for p in user_guide.PARTS:
        if p.get("image"):
            assert (user_guide.IMAGES / p["image"]).exists(), p["image"]
            assert c.get(f"/static/guide/{p['image']}").status_code == 200
    steps = c.get("/run/demo/steps").get_data(as_text=True)
    assert steps.count("How to do this step") >= 8 and "/guide#catalog" in steps
    r = c.get("/guide.docx")
    doc = Document(io.BytesIO(r.data))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "Part 2. Connect your two orgs" in text and "git pull" in text
    assert doc.sections[0].header.paragraphs[0]._p.xpath(".//pic:pic")  # company logo
    assert len(doc.inline_shapes) >= 7  # screenshots
    assert "Guide" in c.get("/").get_data(as_text=True)


def test_welcome_page_menu_and_do_this_next(tmp_path, monkeypatch):
    """Home guides a newcomer through three steps; a run's menu is grouped; Do this next has one main button."""
    from cpq2rca.cli import SAMPLE
    from cpq2rca.connectors.mock import FolderConnector
    from cpq2rca.extract import extract
    from cpq2rca.pipeline import analyse
    from cpq2rca.web import app as webapp

    monkeypatch.setenv("CPQ2RCA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CPQ2RCA_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("SF_OAUTH_CLIENT_ID", raising=False)
    runs = tmp_path / "runs"
    c = webapp.create_app(runs).test_client()
    runs.mkdir(exist_ok=True)
    page = c.get("/").get_data(as_text=True)
    assert "Welcome" in page and "Connect your orgs" in page and "Start a rehearsal" in page
    assert "Continue &rarr;" not in page  # no run yet
    extract(FolderConnector(SAMPLE), runs / "demo")
    analyse(runs / "demo")
    page = c.get("/").get_data(as_text=True)
    assert "Continue &rarr;" in page and "steps done" in page and 'class="prog"' in page
    page = c.get("/run/demo/steps").get_data(as_text=True)
    assert 'class="grouped"' in page and '<span class="gl">Review</span>' in page and '<span class="gl">Decide</span>' in page
    assert 'class="main cur"' in page  # Migration steps is the current page
    box = page.split('class="card donext"')[1].split('<div class="card">')[0]
    assert box.count('class="btn"') == 1, box
    orgs = c.get("/orgs").get_data(as_text=True)
    assert "Advanced: paste an SFDX auth URL" in orgs and "SOQL" not in page
