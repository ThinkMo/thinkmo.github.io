"""Check built HTML for missing local links/assets and obsolete canonical URLs."""
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree
import sys

root = Path(sys.argv[1] if len(sys.argv) > 1 else 'public').resolve()
errors = set()
origin = 'https://sunflw.com/'
local_hosts = (urlsplit(origin).netloc, 'thinkmo.github.io')
sitemap_urls = set()


class Page(HTMLParser):
    def __init__(self, relative):
        super().__init__()
        self.relative = relative
        self.analytics = 0
        self.redirect = False
        self.noindex = False
        self.canonicals = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'script' and attrs.get('src') == '/js/analytics.js':
            self.analytics += 1
        if tag == 'meta' and attrs.get('http-equiv', '').lower() == 'refresh':
            self.redirect = True
        if tag == 'meta' and attrs.get('name') == 'robots' and 'noindex' in attrs.get('content', '').lower():
            self.noindex = True
        if tag == 'script' and attrs.get('src', '').endswith(('cdn-city.livere.com/js/embed.dist.js', '.disqus.com/embed.js')):
            errors.add(f'{self.relative}: contains a legacy comment provider')
        if tag == 'script' and attrs.get('src') == 'https://giscus.app/client.js':
            expected = {
                'data-repo': 'ThinkMo/thinkmo.github.io',
                'data-repo-id': 'MDEwOlJlcG9zaXRvcnk4NTIxMTg3OA==',
                'data-category': 'Announcements',
                'data-category-id': 'DIC_kwDOBRQ65s4DFThr',
                'data-mapping': 'pathname',
                'data-lang': 'zh-CN',
            }
            for key, value in expected.items():
                if attrs.get(key) != value:
                    errors.add(f'{self.relative}: invalid Giscus setting {key}')
        if tag == 'link' and attrs.get('rel') == 'canonical':
            self.canonicals.append(attrs.get('href'))
            if not attrs.get('href', '').startswith(origin):
                errors.add(f'{self.relative}: incorrect canonical URL')
        for key in ('href', 'src'):
            value = attrs.get(key, '')
            if not value or value.startswith('#'):
                continue
            url = urlsplit(urljoin(origin + self.relative, value))
            if url.scheme not in ('http', 'https') or url.netloc not in local_hosts:
                continue
            if url.path.startswith('/media/'):
                continue
            target = root / unquote(url.path).lstrip('/')
            if not target.is_file() and not (target / 'index.html').is_file():
                errors.add(f'{self.relative}: missing {value}')


for required in ('index.html', '404.html', 'index.xml', 'sitemap.xml', 'robots.txt'):
    if not (root / required).is_file():
        errors.add(f'Missing required output: {required}')
robots = root / 'robots.txt'
if robots.is_file() and f'Sitemap: {urljoin(origin, "sitemap.xml")}' not in robots.read_text(encoding='utf-8').splitlines():
    errors.add('robots.txt: missing canonical sitemap URL')
sitemap = root / 'sitemap.xml'
if sitemap.is_file():
    try:
        urls = ElementTree.parse(sitemap).findall('.//{http://www.sitemaps.org/schemas/sitemap/0.9}loc')
    except ElementTree.ParseError:
        errors.add('sitemap.xml: invalid XML')
    else:
        if not urls:
            errors.add('sitemap.xml: no URLs')
        for url in urls:
            if not (url.text or '').startswith(origin):
                errors.add(f'sitemap.xml: incorrect canonical URL {url.text}')
            else:
                sitemap_urls.add(url.text)
feed = root / 'index.xml'
if feed.is_file():
    try:
        links = [item.findtext('link') for item in ElementTree.parse(feed).findall('channel/item')]
    except ElementTree.ParseError as error:
        errors.add(f'index.xml: invalid RSS: {error}')
    else:
        if not links or not set(links).issubset(sitemap_urls):
            errors.add('index.xml: expected article links from sitemap.xml')
legacy_paths = Path(__file__).with_name('legacy-paths.txt').read_text(encoding='utf-8').splitlines()
for relative in legacy_paths:
    if not (root / relative).is_file():
        errors.add(f'Missing legacy article URL: {relative}')
retired_paths = Path(__file__).with_name('retired-paths.txt').read_text(encoding='utf-8').splitlines()
for relative in retired_paths:
    if (root / relative).is_file():
        errors.add(f'Retired article URL unexpectedly published: {relative}')
pages = list(root.rglob('*.html'))
sitemap_paths = {unquote(urlsplit(url).path).lstrip('/') + 'index.html': url for url in sitemap_urls}
for path in pages:
    relative = path.relative_to(root).as_posix()
    html = path.read_text(encoding='utf-8')
    page = Page(relative)
    page.feed(html)
    if not page.redirect and page.analytics != 1:
        errors.add(f'{relative}: expected one Analytics loader')
    if relative in sitemap_paths:
        expected = sitemap_paths.pop(relative)
        if page.redirect or page.noindex or page.canonicals != [expected]:
            errors.add(f'{relative}: sitemap page must be indexable and canonical at {expected}')
for missing in sitemap_paths:
    errors.add(f'sitemap.xml: missing {missing}')
if errors:
    sys.exit('\n'.join(sorted(errors)))
print(f'Validated {len(pages)} HTML files, {len(legacy_paths)} legacy URLs, and {len(retired_paths)} retired URLs: OK.')
