"""验证独立 Apache/PHP 环境中的认证头透传及 CGI 请求头转换。"""
import copy
import importlib.util
import json
from pathlib import Path
import uuid

spec = importlib.util.spec_from_file_location(
    'php_version', Path(__file__).with_name('acceptance-php-version.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
web = fixtures.web

SCRIPT = '''<?php
header('Content-Type: application/json');
$keys = ['HTTP_AUTHORIZATION', 'HTTP_ACCEPT', 'HTTP_COOKIE', 'HTTP_ORIGIN',
         'HTTP_X_API_KEY', 'HTTP_X_REQUEST_ID', 'HTTP_PROXY',
         'CONTENT_TYPE', 'CONTENT_LENGTH'];
$result = ['version' => PHP_VERSION, 'body' => file_get_contents('php://input')];
foreach ($keys as $key) { $result[$key] = $_SERVER[$key] ?? null; }
echo json_encode($result);
'''


def verify(session, entries, version):
    count = 0
    for port, prefix, host in entries:
        for route in ('index.php', 'api/items?mode=test'):
            for name, value in (
                    ('Authorization', 'Bearer fixture-only-token'),
                    ('authorization', 'Bearer lowercase-fixture'),
                    ('Authorization', 'Basic Zml4dHVyZTpub3QtYS1jcmVkZW50aWFs'),
                    (None, None)):
                headers = {
                    'Accept': 'application/json', 'Cookie': 'fixture=one',
                    'Origin': 'http://fixture.localhost', 'X-Api-Key': 'fixture-only-key',
                    'X-Request-Id': 'request-fixture', 'Proxy': 'http://invalid.example',
                    'Content-Type': 'text/plain',
                }
                if name is not None:
                    headers[name] = value
                status, _, body = session.get(
                    port, prefix + route, host=host, method='POST',
                    body='request-body', headers=headers)
                assert status == 200, f'HTTP {status}: {version} {host} {prefix}{route}'
                data = json.loads(body)
                expected = {
                    'version': version, 'body': 'request-body',
                    'HTTP_AUTHORIZATION': value, 'HTTP_ACCEPT': 'application/json',
                    'HTTP_COOKIE': 'fixture=one', 'HTTP_ORIGIN': 'http://fixture.localhost',
                    'HTTP_X_API_KEY': 'fixture-only-key', 'HTTP_X_REQUEST_ID': 'request-fixture',
                    'HTTP_PROXY': None, 'CONTENT_TYPE': 'text/plain', 'CONTENT_LENGTH': '12',
                }
                for key, expected_value in expected.items():
                    assert data.get(key) == expected_value, (
                        f'{version} {host} {prefix}{route}: {key} mismatch')
                count += 1
        status, _, body = session.get(port, prefix + 'private/index.php', host=host,
                                     headers={'Authorization': 'Bearer fixture-only-token'})
        assert status == 200 and json.loads(body)['HTTP_AUTHORIZATION'] is None, (
            f'{version} {host}: CGIPassAuth Off override failed')
        count += 1
    return count


def run_version(name, version):
    web.ROOT = web.WORKSPACE / 'testwork' / ('request-headers-' + uuid.uuid4().hex[:12])
    web.checked(web.ROOT).mkdir(parents=True)
    fixtures.copy_package('apache', 'apache-2.4.69')
    fixtures.copy_package('php', name)
    session = web.Session()
    count = 0
    try:
        session.call('scan')
        packages = session.snapshot['packages']
        assert all(p['error'] is None for p in packages), 'Component discovery failed'
        config = copy.deepcopy(session.snapshot['config'])
        http_port, php_port, directory_port = fixtures.free_ports(3)
        config.update(http_port=http_port, http_address='127.0.0.1')
        php = config['php'][0]
        php.update(port=php_port, workers=1, usage='normal', directory_entry=dict(
            enabled=True, port=directory_port, directory='www/header fixture/public',
            address='127.0.0.1'))
        config['projects'] = [dict(id='headers', directory='www/header fixture',
            document_root='public', php=php['package'], enabled=True, listed=True,
            lan_access=False, virtual_host=True, domain='headers.localhost')]
        site = web.ROOT / 'www/header fixture/public'
        web.write(site / 'index.php', SCRIPT)
        web.write(site / '.htaccess', 'RewriteEngine On\nRewriteCond %{REQUEST_FILENAME} !-f\n'
                  'RewriteCond %{REQUEST_FILENAME} !-d\nRewriteRule ^ index.php [L]\n')
        web.write(site / 'private/index.php', SCRIPT)
        web.write(site / 'private/.htaccess', 'CGIPassAuth Off\n')
        session.call('apply', config=config)

        # 旧管理段与自定义配置作为升级夹具；启动时应补齐透传设置。
        conf = web.checked(web.ROOT / 'config/services/apache/httpd.conf')
        baseline = web.checked(conf.with_suffix('.managed.json'))
        metadata = json.loads(baseline.read_text(encoding='utf-8'))
        original = conf.read_text(encoding='utf-8')
        body = original[len(metadata['head']):len(original) - len(metadata['tail'])]
        custom = '\n# request-header fixture\nKeepAliveTimeout 3\n'
        metadata['tail'] = metadata['tail'].replace('CGIPassAuth On\n', '')
        web.write(conf, metadata['head'] + body + custom + metadata['tail'])
        web.write(baseline, json.dumps(metadata))
        session.call('start', id='apache')
        entries = [(http_port, '/headers/', 'localhost'),
                   (http_port, '/', 'headers.localhost'),
                   (directory_port, '/', 'localhost')]
        count += verify(session, entries, version)
        assert custom in conf.read_text(encoding='utf-8'), 'Custom configuration lost'
        session.call('reload', id='apache')
        count += verify(session, entries, version)
        session.call('stop_all')
        session.call('start', id='apache')
        count += verify(session, entries, version)
    finally:
        try:
            session.call('stop_all')
            assert not any(row['running'] for row in session.snapshot['rows'])
        finally:
            session.process.stdin.close()
            session.process.wait(timeout=15)
    return dict(environment=str(web.ROOT), executable=str(web.EXE),
                packages=[dict(name=p['name'], version=p['version']) for p in packages],
                checked_requests=count, stopped=True)


def main():
    results = []
    for name, version in fixtures.VERSIONS.items():
        if name == fixtures.CUSTOM:
            continue
        result = run_version(name, version)
        results.append(result)
        print(f'PASS PHP {version}: {result["checked_requests"]} requests; services stopped', flush=True)
    build = web.checked(web.EXE).stat()
    evidence = dict(
        executable=dict(path=str(web.EXE), size=build.st_size, modified_ns=build.st_mtime_ns),
        coverage=['项目路径、域名及 PHP 目录入口', '直接 PHP 请求及 htaccess 重写',
                  'Bearer、Basic、小写头名称及无认证头请求', '普通请求头、正文及 CGI 变量映射',
                  'Proxy 过滤及目录内 CGIPassAuth Off 覆盖',
                  '旧管理段更新及自定义配置保留', 'Apache 重加载及完整停止后启动'],
        results=results)
    web.write(web.WORKSPACE / 'testwork/evidence/request-headers.json',
              json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
