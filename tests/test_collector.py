import unittest
from unittest.mock import patch
from types import SimpleNamespace
from collector import parse_location, collect_api, quality_issues, crawl


class Response:
    status_code = 200
    content = b'{}'
    def __init__(self, payload): self.payload = payload
    def json(self): return self.payload


class Client:
    def __init__(self, pages): self.pages = iter(pages)
    def get(self, *args, **kwargs): return Response(next(self.pages))


class Archive:
    def save(self, *args): return 1


class CollectorTests(unittest.TestCase):
    def test_preserves_multiple_care_offerings_and_zip(self):
        html = '''<h1>Community</h1><dl class="detail"><dt>Address</dt>
        <dd>10 Main St<br>Example City, OH 01234</dd><dt>Care Offerings</dt>
        <dd><span class="badge">Assisted Living</span><span class="badge">Memory Support</span></dd></dl>'''
        result = parse_location(html, 'https://example.test')
        self.assertEqual(result['zip'], '01234')
        self.assertEqual(result['care_offerings'], ['Assisted Living', 'Memory Support'])

    def test_malformed_location_fails(self):
        with self.assertRaises(ValueError): parse_location('<h1>Community</h1>', 'example')

    def test_all_api_pages(self):
        pages = [{'data': [{'account_id': 'a'}], 'total': 2, 'page': 1},
                 {'data': [{'account_id': 'b'}], 'total': 2, 'page': 2}]
        self.assertEqual(set(collect_api(Client(pages), Archive(), 'accounts')), {'a', 'b'})

    def test_repeated_api_records_fail(self):
        pages = [{'data': [{'account_id': 'a'}], 'total': 2, 'page': 1},
                 {'data': [{'account_id': 'a'}], 'total': 2, 'page': 2}]
        with self.assertRaises(ValueError): collect_api(Client(pages), Archive(), 'accounts')

    def test_incomplete_api_fails(self):
        with self.assertRaises(ValueError):
            collect_api(Client([{'data': [], 'total': 1, 'page': 1}]), Archive(), 'accounts')

    def test_crawl_includes_homepage_only_location(self):
        detail = '<h1>Community</h1><dl class="detail"><dt>Address</dt><dd>10 Main St<br>City, OH 12345</dd><dt>Care Offerings</dt><dd><span class="badge">Assisted Living</span></dd></dl>'
        pages = {'/': '<a href="/communities/new">New</a>', '/about': '',
                 '/communities': 'Page 1 of 1 · 1 communities listed <a href="/communities/one">One</a>',
                 '/communities/one': detail, '/communities/new': detail}
        with patch('collector.get', side_effect=lambda client, path: SimpleNamespace(content=('<meta charset="utf-8">' + pages[path]).encode())):
            records, summary = crawl(None, Archive())
        self.assertEqual(len(records), 2)
        self.assertEqual(summary['directory_locations'], 1)
        self.assertEqual(len(summary['additional_locations']), 1)

    def test_crawl_blocks_missing_directory_page(self):
        pages = {'/': '', '/about': '', '/communities': 'Page 1 of 2 · 0 communities listed'}
        with patch('collector.get', side_effect=lambda client, path: SimpleNamespace(content=('<meta charset="utf-8">' + pages[path]).encode())):
            with self.assertRaises(ValueError): crawl(None, Archive())

    def test_financial_and_parent_issues(self):
        issues = quality_issues({'a': ({'parent_id': 'missing', 'lifetime_revenue': None, 'outstanding_ar': 0}, 1)}, {})
        self.assertEqual(len(issues), 2)


if __name__ == '__main__': unittest.main()
