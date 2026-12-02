"""re:Post and Higher Logic parsers against synthetic, hand-written pages."""
import json
import time

from engine.config import SourceConfig
from engine.parsers.base import CrawlContext
from engine.parsers import higherlogic, repost

from test_pipeline import DictState


class Site:
    network_requests = 0

    def __init__(self, pages):
        self.pages, self.fetched = pages, []

    def get_text(self, url, params=None, ttl=None):
        self.fetched.append(url)
        return self.pages[url]


def ctx(parser, site, **options):
    src = SourceConfig(id="src", parser=parser, source_type="forum", options=options)
    return CrawlContext(source=src, fetcher=site, state=DictState())


def next_data(props):
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": props}})}</script>'


def test_repost_questions_and_knowledge_center():
    q = {"id": "QU1", "title": "Glue job fails on JDBC", "language": "en", "createdAt": "2025-01-02T03:04:05.000Z",
         "description": "My **Glue 4.0** job times out.", "votes": 3, "views": 99,
         "tags": [{"name": "AWS Glue"}], "author": {"id": "U1", "displayName": "asker"},
         "answers": [{"id": "AN1", "accepted": True, "status": "APPROVED", "body": "Add a VPC endpoint.", "votes": 5,
                      "createdAt": "2025-01-03T00:00:00.000Z",
                      "author": {"id": "U2", "displayName": "helper", "isAwsEmployee": True, "isExpert": True}},
                     {"id": "AN2", "status": "PENDING", "body": "spam", "author": {}}]}
    kc = {"id": "KC1", "language": "en", "title": "How do I start a Glue job after a crawler?",
          "description": "I want to chain them.", "body": "Resolution\n----------\nUse a trigger.",
          "tags": [{"name": "AWS Glue"}], "author": {"displayName": "AWS Official", "isExpert": True}}
    other = {"id": "QU2", "title": "Lambda cold start", "language": "en", "tags": [{"name": "AWS Lambda"}],
             "author": {}, "answers": []}
    site = Site({
        "https://repost.aws/sitemap.xml": "<sitemapindex><sitemap><loc>https://repost.aws/sitemap-0.xml</loc></sitemap></sitemapindex>",
        "https://repost.aws/sitemap-0.xml": "".join(f"<url><loc>https://repost.aws/{p}</loc></url>" for p in [
            "questions/QU1/glue-job-fails-on-jdbc", "knowledge-center/glue-job-after-crawler",
            "ja/knowledge-center/glue-job-after-crawler", "questions/QU2/glue-adjacent-lambda-cold-start",
            "questions/QU3/s3-bucket-policy", "tags/TA1/aws-glue"]),
        "https://repost.aws/questions/QU1/glue-job-fails-on-jdbc": next_data({"question": q}),
        "https://repost.aws/knowledge-center/glue-job-after-crawler": next_data({"kcArticle": kc}),
        "https://repost.aws/questions/QU2/glue-adjacent-lambda-cold-start": next_data({"question": other}),
    })
    docs = list(repost.Parser(ctx("repost", site, include_slugs=["glue"], include_tags="AWS Glue")).crawl())
    assert "https://repost.aws/questions/QU3/s3-bucket-policy" not in site.fetched        # slug filter
    assert not any("/ja/" in u for u in site.fetched)                                     # English only
    by_id = {d.doc_id: d for d in docs}
    assert set(by_id) == {"src:q:QU1", "src:a:AN1", "src:kc:KC1"}                         # tag filter, pending answer dropped
    a = by_id["src:a:AN1"]
    assert a.is_accepted and a.is_vendor_staff and a.extra["recognized_expert"] and a.parent_id == "src:q:QU1"
    assert a.score == 5 and by_id["src:q:QU1"].post_date == 1735787045
    k = by_id["src:kc:KC1"]
    assert k.source_type == "kb" and k.is_vendor_staff and "Use a trigger." in k.content_md


THREAD = """<html><head><title>MIF inbound GUID mismatch | Maximo</title></head><body>
<div id="MainCopy_ctl20_ucMessageList_rptMessageList_pnlRowItem_0">
  <a id="MainCopy_ctl20_ucMessageList_rptMessageList_ProfileImageDisplay_0_NameLink_0" biobubblekey="u-1" href="https://c.example/community/user/profile?UserKey=u-1">Pat Asker</a>
  <span id="MainCopy_ctl20_ucMessageList_rptMessageList_lblApprovedDateEditedBy_0" class="timeAgoFormat text-muted">Posted 3 days ago</span>
  <a data-message-key="m-1">Reply</a>
  <div class="col-md-12 messageContentColumn"><p>Assets arrive with a <b>new GUID</b>.</p>
  <br><br>------------------------------<br>Pat Asker<br>GIS Analyst<br>Some Utility<br>------------------------------<br>
  <div id="MainCopy_ctl20_ucMessageList_rptMessageList_AttachmentPreviewPanel_0"></div></div>
</div>
<div id="MainCopy_ctl20_ucMessageList_rptMessageList_pnlRowItem_1">
  <a id="MainCopy_ctl20_ucMessageList_rptMessageList_ProfileImageDisplay_1_NameLink_1" biobubblekey="u-2" href="https://c.example/community/user/people/sam">Sam Staff</a>
  <span id="MainCopy_ctl20_ucMessageList_rptMessageList_lblApprovedDateEditedBy_1" class="timeAgoFormat text-muted">Posted 03-14-2023 09:12 AM<br>Edited by Sam Staff</span>
  <a data-message-key="m-2">Reply</a>
  <div class="col-md-12 messageContentColumn"><p>Map GLOBALID to the external id in the object structure.</p>
  <br><br>------------------------------<br>Sam Staff<br>Maximo Support<br>IBM<br>------------------------------<br>
  <div id="MainCopy_ctl20_ucMessageList_rptMessageList_AttachmentPreviewPanel_1"></div></div>
</div>
<div id="MainCopy_ctl20_ucMessageList_bestAnswerAlert" class="modal"><h4>New Best Answer</h4></div>
</body></html>"""


def test_higherlogic_thread():
    base = "https://c.example"
    site = Site({
        f"{base}/sitemap.xml": f"<sitemapindex><sitemap><loc>{base}/sitemap-1.xml</loc></sitemap></sitemapindex>",
        f"{base}/sitemap-1.xml": "".join(f"<url><loc>{base}/community/user/{p}</loc></url>" for p in [
            "discussion/mif-inbound-guid-mismatch", "discussion/planning-analytics-cube", "blogs/someone/2026/maximo-tips"]),
        f"{base}/community/user/discussion/mif-inbound-guid-mismatch": THREAD,
    })
    before = time.time()
    docs = list(higherlogic.Parser(ctx("higherlogic", site, base_url=base, include_slugs=["maximo|mif"],
                                       staff_company="^IBM$")).crawl())
    assert len(site.fetched) == 3                                  # 2 sitemaps + the one matching discussion
    q, r = docs
    assert q.kind == "question" and q.title == "MIF inbound GUID mismatch" and q.author == "Pat Asker"
    assert q.author_id == "u-1" and "**new GUID**" in q.content_md and "Some Utility" not in q.content_md
    assert before - 3 * 86400 - 5 <= q.post_date <= time.time() - 3 * 86400 + 5
    assert not q.is_vendor_staff and q.extra["author_label"] == "GIS Analyst / Some Utility"
    assert r.kind == "reply" and r.parent_id == q.doc_id and r.is_vendor_staff and r.author_id == "u-2"
    assert time.strftime("%Y-%m-%d", time.localtime(r.post_date)) == "2023-03-14"


def test_posted_date_formats():
    now = 1_700_000_000
    assert higherlogic.posted_date("Posted an hour ago", now) == now - 3600
    assert higherlogic.posted_date("Posted 2 months ago<br>Edited by X 1 day ago", now) == now - 60 * 86400
    assert higherlogic.posted_date("Posted Mar 14, 2023 09:12 AM", now) is not None
    assert time.strftime("%Y-%m-%d %H:%M", time.localtime(higherlogic.posted_date("Posted 06/01/26 05:16 PM", now))) == "2026-06-01 17:16"
    assert higherlogic.posted_date("whenever", now) is None
