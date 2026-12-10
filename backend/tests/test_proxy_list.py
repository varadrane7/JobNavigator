from backend.api.routes_settings import mask_url_credentials
from backend.scraper.sources.jobspy import proxy_list


def test_proxy_list_splits_on_commas_spaces_and_lines():
    assert sorted(proxy_list("socks5h://u:p@a.example:1080, socks5h://u:p@b.example:1080\nhttp://c.example:89")) == [
        "http://c.example:89", "socks5h://u:p@a.example:1080", "socks5h://u:p@b.example:1080"]
    assert proxy_list("") == [] and proxy_list(None) == []


def test_mask_hides_credentials_of_every_proxy_in_a_list():
    assert mask_url_credentials("socks5h://u:p@a.example:1080, socks5h://u:p@b.example:1080") == \
        "socks5h://••••@a.example:1080, socks5h://••••@b.example:1080"
    assert mask_url_credentials("http://u:p@a.example:89") == "http://••••@a.example:89"


def test_linkedin_429_retries_on_another_proxy(monkeypatch):
    import pandas as pd
    import jobspy
    from backend.scraper.sources import jobspy as js
    calls = []

    def fake(**kw):
        calls.append(kw["proxies"])
        if len(calls) < 3:
            df = pd.DataFrame()
            df.attrs["errors"] = {"linkedin": "response status code 429"}
            return df
        return pd.DataFrame([{"site": "linkedin", "job_url": "u"}])
    monkeypatch.setattr(jobspy, "scrape_jobs", fake)
    df = js._scrape_with_proxy_retry({"site_name": ["linkedin"], "proxies": ["a", "b"]})
    assert len(calls) == 3 and not df.empty
    calls.clear()
    js._scrape_with_proxy_retry({"site_name": ["linkedin"], "proxies": ["a"]})
    assert len(calls) == 1          # one proxy: nothing else to try
