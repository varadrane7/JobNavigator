from backend.api.routes_settings import mask_url_credentials
from backend.scraper.sources.jobspy import proxy_list


def test_proxy_list_splits_on_commas_spaces_and_lines():
    assert proxy_list("socks5h://u:p@a.example:1080, socks5h://u:p@b.example:1080\nhttp://c.example:89") == [
        "socks5h://u:p@a.example:1080", "socks5h://u:p@b.example:1080", "http://c.example:89"]
    assert proxy_list("") == [] and proxy_list(None) == []


def test_mask_hides_credentials_of_every_proxy_in_a_list():
    assert mask_url_credentials("socks5h://u:p@a.example:1080, socks5h://u:p@b.example:1080") == \
        "socks5h://••••@a.example:1080, socks5h://••••@b.example:1080"
    assert mask_url_credentials("http://u:p@a.example:89") == "http://••••@a.example:89"
