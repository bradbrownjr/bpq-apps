#!/usr/bin/env python3
"""Tests for nodemap.py. No radio, network or node needed.

Run from the repo root:  python3 -m unittest discover -s utilities/tests
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time as real_time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
sys.modules.setdefault('telnetlib', types.ModuleType('telnetlib'))

import nodemap  # noqa: E402

PBBS_PROMPT = 'ENTER COMMAND:  B,J,K,L,R,S, or Help >'
PBBS_HELP = ('B(ye)       PBBS WILL DISCONNECT\r\n'
             'J(heard)    CALLSIGNS WITH DAYSTAMP\r\n' + PBBS_PROMPT)

BPQ = {
    '?': 'BURG:KS1R-15} BBS CHAT CONNECT BYE INFO NODES PORTS ROUTES USERS MHEARD\r\n',
    'PORTS': 'BURG:KS1R-15} Ports\r\n  1 145.01 MHz @ 1200 Baud\r\n  9 Telnet Server\r\n',
    'NODES': 'BURG:KS1R-15} Nodes\r\nBURG:KS1R-15  CMBWBK:KC1JMH-15\r\n',
    'ROUTES': 'BURG:KS1R-15} Routes\r\n> 1 KC1JMH-15  200 4!\r\n',
    'MHEARD 1': 'BURG:KS1R-15} Heard List for Port 1\r\nKC1JMH-15  00:00:00:03\r\n',
    'INFO': 'BURG:KS1R-15} BPQ32 Node BURG - Phippsburg, ME  FN53CT\r\n',
}


class FakeClock(object):
    """time, except sleep() moves the clock instead of waiting."""
    offset = 0

    def __getattr__(self, name):
        return getattr(real_time, name)

    def time(self):
        return real_time.time() + FakeClock.offset

    def sleep(self, seconds):
        FakeClock.offset += seconds


class FakeNode(object):
    """Stands in for the telnet session to one node."""

    def __init__(self, reply, dies_after=None):
        self.reply = reply
        self.dies_after = dies_after
        self.sent = []
        self.pending = b''

    def write(self, data):
        command = data.decode().strip()
        if self.dies_after is not None and len(self.sent) >= self.dies_after:
            raise EOFError
        self.sent.append(command)
        self.pending += self.reply(command).encode()

    def read_very_eager(self):
        data, self.pending = self.pending, b''
        return data

    def close(self):
        pass


def bpq(command):
    return BPQ.get(command, '')


class NodemapTest(unittest.TestCase):

    def setUp(self):
        self.real_time = nodemap.time
        nodemap.time = FakeClock()
        self.cwd = os.getcwd()
        self.dir = tempfile.mkdtemp()
        os.chdir(self.dir)
        self.crawler = self.new_crawler()

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.dir)
        nodemap.time = self.real_time

    def quiet(self, function, *args, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return function(*args, **kwargs)

    def new_crawler(self):
        crawler = self.quiet(nodemap.NodeCrawler, callsign='WS1EC', port=8010,
                             resolve_locations=False)
        crawler.callsign = 'WS1EC'
        return crawler

    def crawl(self, callsign, node, path=('KC1JMH',)):
        self.crawler._connect_to_node = lambda _path: node
        self.quiet(self.crawler.crawl_node, callsign, list(path))
        return self.crawler.nodes.get(callsign)

    def export(self, existing, fresh=None, connections=(), crawled=()):
        """Merge a crawl result into an existing nodemap.json."""
        existing.setdefault('connections', [])
        with open('nodemap.json', 'w') as f:
            json.dump(existing, f)
        crawler = self.new_crawler()
        self.quiet(crawler._load_history, existing['nodes'])
        crawler.nodes = fresh or {}
        crawler.connections = list(connections)
        crawler.freshly_crawled = {c.split('-')[0] for c in crawled}
        crawler.crawled_records = set(crawled)
        self.quiet(crawler.export_json, 'nodemap.json', merge=True)
        with open('nodemap.json') as f:
            return json.load(f)


class CrawlTest(NodemapTest):

    def test_complete_crawl(self):
        record = self.crawl('KS1R-15', FakeNode(bpq))
        self.assertEqual([p['number'] for p in record['ports']], [1, 9])
        self.assertEqual(record['type'], 'BPQ')
        self.assertIn('BBS', record['applications'])
        self.assertIs(record['partial'], False)
        history = self.crawler.node_history['KS1R']
        self.assertEqual((history['crawl_attempts'], history['crawl_successes']), (1, 1))
        self.assertEqual([(c['from'], c['to']) for c in self.crawler.connections],
                         [('KS1R-15', 'KC1JMH')])

    def assertNotCrawled(self, call, answered=False):
        self.assertNotIn(call, self.crawler.freshly_crawled)
        history = self.crawler.node_history[call]
        self.assertEqual(history['crawl_attempts'], 1)
        self.assertEqual(history.get('crawl_successes', 0), 0)
        self.assertEqual(history['consecutive_failures'], 0 if answered else 1)
        self.assertEqual(self.crawler._node_status(call, {}), 'online' if answered else 'unreachable')
        self.assertIn(call, self.crawler.crawl_failures)

    def test_link_dropped_at_once_is_a_failure(self):
        self.assertIsNone(self.crawl('KS1R-15', FakeNode(bpq, dies_after=1)))
        self.assertNotCrawled('KS1R')
        self.assertNotIn('KS1R-15', self.crawler.visited)

    def test_link_dropped_midway_keeps_what_was_read(self):
        record = self.crawl('KS1R-15', FakeNode(bpq, dies_after=3))
        self.assertIs(record['partial'], True)
        self.assertEqual(len(record['ports']), 2)
        self.assertNotCrawled('KS1R', answered=True)

    def test_disconnect_notice_is_not_info(self):
        def reply(command):
            return '*** Disconnected from Stream 1\r\n' if command == 'INFO' else bpq(command)
        node = FakeNode(reply)
        record = self.crawl('KS1R-15', node)
        self.assertIs(record['partial'], True)
        self.assertFalse(record.get('info'))
        self.assertNotCrawled('KS1R', answered=True)
        # Nothing more is asked: it would be answered by some other node.
        self.assertEqual(node.sent[-2:], ['INFO', 'BYE'])

    def test_silent_node_is_a_failure(self):
        self.assertIsNone(self.crawl('K1WJY-10', FakeNode(lambda command: '')))
        self.assertNotCrawled('K1WJY')

    def test_mailbox_has_no_applications(self):
        record = self.crawl('WD1F-1', FakeNode(
            lambda command: PBBS_HELP if command == '?' else PBBS_PROMPT))
        self.assertEqual(record['type'], 'Mailbox')
        self.assertEqual(record['applications'], [])
        self.assertIn('WD1F', self.crawler.freshly_crawled)

    def test_history_is_kept_per_base_call(self):
        self.crawler._load_history({'K1WJY-10': {'last_seen': '2026-08-21 01:01:26'}})
        self.crawler._record_crawl_result('K1WJY-10', True)
        self.crawler.freshly_crawled.add('K1WJY')
        record = {}
        self.crawler._apply_temporal_fields('K1WJY-10', record)
        self.assertEqual(record['crawl_successes'], 1)
        self.assertEqual(record['status'], 'online')
        self.assertTrue(record['last_crawled'])


class SlowNode(FakeNode):
    """Answers in order, each reply a set time after its command."""

    def __init__(self, reply, delay, banner=''):
        FakeNode.__init__(self, reply)
        self.delay = delay
        self.due = [(0, banner)] if banner else []

    def write(self, data):
        command = data.decode().strip()
        self.sent.append(command)
        self.due.append((nodemap.time.time() + self.delay(command), self.reply(command)))

    def read_very_eager(self):
        data = ''
        while self.due and self.due[0][0] <= nodemap.time.time():
            data += self.due.pop(0)[1]
        return data.encode()


class LateReplyTest(NodemapTest):

    def assertCompleteCrawl(self, record):
        self.assertIs(record['partial'], False)
        self.assertEqual([p['number'] for p in record['ports']], [1, 9])
        self.assertEqual(record['applications'], ['BBS', 'CHAT'])
        self.assertEqual(record['alias'], 'BURG')
        self.assertEqual(record['neighbors'], ['KC1JMH'])
        self.assertEqual(record['direct_routes']['KC1JMH']['quality'], 200)
        self.assertIn('Phippsburg', record['info'])

    def test_first_reply_later_than_the_command_timeout(self):
        # 2 hops: a command is given 60s
        node = SlowNode(bpq, lambda command: 70)
        self.assertCompleteCrawl(self.crawl('KS1R-15', node))
        self.assertEqual(node.sent.count('?'), 1)

    def test_long_silence_before_one_reply(self):
        node = SlowNode(bpq, lambda command: 400 if command == 'ROUTES' else 5)
        self.assertCompleteCrawl(self.crawl('KS1R-15', node))

    def test_list_that_stops_mid_line_is_waited_for(self):
        # K1LX-15 took 27s to send the rest of its NODES reply
        class Pausing(SlowNode):
            def write(self, data):
                SlowNode.write(self, data)
                due, text = self.due.pop()
                if text.startswith('BURG:KS1R-15} Heard'):
                    self.due.append((due, text[:-20]))
                    self.due.append((due + 27, text[-20:]))
                else:
                    self.due.append((due, text))
        self.assertCompleteCrawl(self.crawl('KS1R-15', Pausing(bpq, lambda command: 5)))

    def test_list_from_a_node_on_the_way_is_waited_for(self):
        self.crawler.loaded_nodes = {'KS1R-15': {'ports': [{'number': 1}]}}
        node = SlowNode(bpq, lambda command: 90)
        stream = nodemap.ReplyStream()
        ask = lambda command: self.quiet(self.crawler._ask_hop, node, command, 3, 'KS1R', stream)
        self.assertIn('CMBWBK:KC1JMH-15', ask('NODES'))
        self.assertIn('> 1 KC1JMH-15', ask('ROUTES'))
        silent = FakeNode(lambda command: '')
        self.assertEqual(self.quiet(self.crawler._ask_hop, silent, 'NODES', 3, 'KS1R', nodemap.ReplyStream()), '')

    def test_welcome_text_is_not_the_reply_to_the_first_command(self):
        node = SlowNode(bpq, lambda command: 40,
                        banner='Node - Phippsburg, ME  FN53CT \r\nUse "?" for commands and "I" for info.\r\n')
        self.assertCompleteCrawl(self.crawl('KS1R-15', node))

    def test_reply_that_never_comes_makes_the_crawl_partial(self):
        node = FakeNode(lambda command: '' if command == 'ROUTES' else bpq(command))
        record = self.crawl('KS1R-15', node)
        self.assertIs(record['partial'], True)
        self.assertEqual(len(record['ports']), 2)
        self.assertNotIn('KS1R', self.crawler.freshly_crawled)
        self.assertEqual(node.sent[-2:], ['ROUTES', 'BYE'])

    def test_unknown_command_is_an_answer(self):
        def reply(command):
            return ('BURG:KS1R-15} Invalid command - Enter ? for command list\r\n'
                    if command.startswith('MHEARD') else bpq(command))
        record = self.crawl('KS1R-15', FakeNode(reply))
        self.assertIs(record['partial'], False)

    def test_stored_heard_list_is_not_commands(self):
        node = {'type': 'BPQ', 'partial': False, 'applications': ['Heard', 'Port', 'WD1O-14'],
                'commands': ['LLNWDB:K1LX-15}', 'Heard', 'List', 'Port', 'WD1O-14']}
        self.crawler._tidy_record(node)
        self.assertEqual((node['applications'], node['commands'], node['partial']), ([], [], True))


class RouteTest(NodemapTest):

    NODES = {
        'WS1EC': {'direct_routes': {'WD1O': {'quality': 240, 'port': 1}}},
        'WD1O-14': {'direct_routes': {'N1QFY': 200, 'KS1R': 200}},
        'N1QFY-15': {'neighbors': ['AB1KI']},                       # heard only
        'KS1R-15': {'direct_routes': {'AB1KI': 240}}, 'AB1KI-15': {'neighbors': ['K1WJY']},
        'K1WJY-10': {}}

    def run_c(self, dead_links, extra=None):
        """Run -c K1WJY-10 with some links dead. Returns (crawler, paths tried)."""
        with open('nodemap.json', 'w') as f:
            json.dump({'nodes': dict(self.NODES, **(extra or {})), 'connections': []}, f)
        crawler = self.new_crawler()
        crawler.cli_forced_ssids = {'K1WJY': 'K1WJY-10'}
        tried = []

        def connect(path):
            hops = [p.split('-')[0] for p in path]
            tried.append(hops[:-1])
            for link in zip(['WS1EC'] + hops, hops):
                crawler.last_failed_link = link
                if link in dead_links:
                    return None
            return FakeNode(lambda command: PBBS_PROMPT)
        crawler._connect_to_node = connect
        self.quiet(crawler.crawl_network, forced_target='K1WJY')
        return crawler, tried

    def test_measured_link_is_preferred_to_one_only_heard(self):
        self.assertEqual(self.run_c(())[1], [['WD1O', 'KS1R', 'AB1KI']])

    def test_failed_link_does_not_rule_out_the_node_behind_it(self):
        crawler, tried = self.run_c({('KS1R', 'AB1KI')})
        self.assertEqual(tried, [['WD1O', 'KS1R', 'AB1KI'], ['WD1O', 'N1QFY', 'AB1KI']])
        self.assertIn('K1WJY', crawler.freshly_crawled)

    def test_node_never_called_is_not_counted_as_failed(self):
        crawler, tried = self.run_c({('KS1R', 'AB1KI'), ('N1QFY', 'AB1KI')})
        self.assertEqual(len(tried), 2)
        self.assertEqual(crawler.failed, {'K1WJY'})                 # still reported
        self.assertEqual(crawler.node_history.get('K1WJY', {}).get('consecutive_failures', 0), 0)
        self.assertNotIn(crawler._node_status('K1WJY-10', {}), ('offline', 'unreachable'))

    def test_node_that_does_not_answer_is_counted(self):
        crawler, _ = self.run_c({('AB1KI', 'K1WJY')})
        self.assertEqual(crawler.node_history['K1WJY']['consecutive_failures'], 1)
        self.assertEqual(crawler._node_status('K1WJY-10', {}), 'unreachable')

    def test_renamed_node_is_not_used_as_a_hop(self):
        nodes = json.loads(json.dumps(self.NODES))
        nodes['KS1R-15'].update(alias='BURG', gridsquare='FN53ct')
        nodes['K1LX-15'] = {'alias': 'BURG', 'gridsquare': 'FN53CT', 'last_crawled': '2026-12-30 20:55:03'}
        self.assertEqual(self.crawler._find_path_to_node('K1WJY', nodes), ['WD1O', 'N1QFY', 'AB1KI'])
        self.assertEqual(self.crawler._find_path_to_node('KS1R', nodes), ['WD1O'])

    def test_several_routes_failing_is_one_failure(self):
        crawler, tried = self.run_c({('AB1KI', 'K1WJY'), ('W1LH', 'K1WJY')}, extra={
            'KS1R-15': {'direct_routes': {'AB1KI': 240, 'W1LH': 200}},
            'W1LH-6': {'direct_routes': {'K1WJY': 200}}})
        self.assertEqual([t[-1] for t in tried], ['W1LH', 'AB1KI'])
        self.assertEqual(crawler.node_history['K1WJY']['consecutive_failures'], 1)
        self.assertEqual(crawler._node_status('K1WJY-10', {}), 'unreachable')

    def test_known_good_path_does_not_repeat_the_target(self):
        self.crawler._record_path_result('K1WJY-10', ['WD1O', 'N1QFY', 'AB1KI', 'K1WJY-10'], True)
        self.assertEqual(self.crawler._find_path_to_node('K1WJY', self.NODES), ['WD1O', 'N1QFY', 'AB1KI'])
        self.crawler.failed_links.add(('N1QFY', 'AB1KI'))
        self.assertEqual(self.crawler._find_path_to_node('K1WJY', self.NODES), ['WD1O', 'KS1R', 'AB1KI'])


class CommandLineTest(NodemapTest):

    def run_main(self, args, codes=(), reached=True):
        """Run main(). Returns (exit code, child runs as (args, user, password))."""
        import subprocess
        runs, codes = [], list(codes)

        def call(command, env=None, stdin=None):
            if command[1].endswith('nodemap-html.py'):
                self.assertEqual(stdin, subprocess.DEVNULL)     # must not ask
                return 0
            runs.append((command[2:], (env or {}).get('NODEMAP_USER'), (env or {}).get('NODEMAP_PASS')))
            return codes.pop(0) if codes else 0

        def crawl(crawler, start_node=None, forced_target=None):
            crawler.crawled_with = (crawler.username, crawler.password)
            self.used = crawler
            if reached:
                crawler.freshly_crawled.add(forced_target)
        saved = (sys.argv, subprocess.call, nodemap.NodeCrawler.crawl_network, dict(os.environ))
        sys.argv = ['nodemap.py'] + args
        subprocess.call, nodemap.NodeCrawler.crawl_network = call, crawl
        try:
            self.quiet(nodemap.main)
            return 0, runs
        except SystemExit as e:
            return e.code or 0, runs
        finally:
            sys.argv, subprocess.call, nodemap.NodeCrawler.crawl_network = saved[:3]
            os.environ.clear()
            os.environ.update(saved[3])

    LOGIN = ['-u', 'N0CALL', '-p', 'secret']

    def test_several_targets_run_in_order_with_one_login(self):
        code, runs = self.run_main(['-c', 'AB1KI-15', '-c', 'k1wjy-10', '-l'] + self.LOGIN)
        self.assertEqual(code, 0)
        self.assertEqual(runs, [(['-c', 'AB1KI-15', '-y', '-l'], 'N0CALL', 'secret'),
                                (['-c', 'K1WJY-10', '-y', '-l'], 'N0CALL', 'secret')])

    def test_stops_at_the_first_target_that_fails(self):
        code, runs = self.run_main(['-c', 'AB1KI-15', '-c', 'K1WJY-10'] + self.LOGIN, codes=[1])
        self.assertEqual((code, len(runs)), (1, 1))

    def test_exit_code_says_whether_the_target_was_crawled(self):
        os.environ.update(NODEMAP_USER='N0CALL', NODEMAP_PASS='secret')
        self.assertEqual(self.run_main(['1', 'WS1EC', '-c', 'AB1KI-15', '-y'])[0], 0)
        self.assertEqual(self.used.crawled_with, ('N0CALL', 'secret'))
        os.environ.update(NODEMAP_USER='N0CALL', NODEMAP_PASS='secret')
        self.assertEqual(self.run_main(['1', 'WS1EC', '-c', 'AB1KI-15', '-y'], reached=False)[0], 1)


class PortTest(NodemapTest):

    def check(self, description, port_type, frequency):
        port = self.crawler._parse_ports('Ports\r\n  1 ' + description)[0]
        self.assertEqual((port['port_type'], port['frequency']), (port_type, frequency), description)
        self.assertEqual(port['is_rf'], port_type != 'ip', description)

    def test_ports(self):
        for description, port_type, frequency in (
                ('145.01 MHz @ 1200 Baud', 'rf', 145.01),
                ('433.300 MHz 1200 BAUD', 'rf', 433.3),
                ('440 MHz 9600 baud', 'rf', 440.0),
                ('2 MeterPort 144.990', 'rf', 144.99),
                ('RF Port (Kantronics KPC-3 Plus)', 'rf', None),
                ('145.010 MHz Dipole antenna', 'rf', 145.01),
                ('145.010 MHz site equipment', 'rf', 145.01),
                ('145.030 MHz VARA FM', 'rf', 145.03),
                ('VARA FM', 'rf', None),
                ('7.101 MHz packet', 'hf', 7.101),
                ('14105 kHz USB', 'hf', 14.105),
                ('7.101 VARA', 'hf', 7.101),
                ('KPC firmware 9.1', 'rf', None),
                ('40M AX25 300bps', 'hf', None),
                ('40M IL2P', 'hf', None),
                ('2M IL2P', 'rf', None),
                ('40M VARA', 'hf', None),
                ('Pactor Link', 'hf', None),
                ('ARDOP', 'hf', None),
                ('AX/IP/UDP', 'ip', None),
                ('AXIP/AXUDP', 'ip', None),
                ('AXIP', 'ip', None),
                ('Telnet Server', 'ip', None),
                ('SSH/Telnet', 'ip', None)):
            self.check(description, port_type, frequency)


class ExportTest(NodemapTest):

    def test_recrawling_one_end_keeps_the_other_ends_link(self):
        ports = [{'number': 1}]
        data = self.export(
            {'nodes': {'AB1KI-15': {'ports': ports}, 'KS1R-15': {'ports': ports}},
             'connections': [{'from': 'AB1KI', 'to': 'KS1R', 'quality': 200},
                             {'from': 'KS1R', 'to': 'AB1KI', 'quality': 100}]},
            {'KS1R-15': {'ports': ports}},
            [{'from': 'KS1R-15', 'to': 'AB1KI', 'quality': 150}], ['KS1R-15'])
        links = {(c['from'], c['to']): c for c in data['connections']}
        self.assertEqual(sorted(links), [('AB1KI', 'KS1R'), ('KS1R-15', 'AB1KI')])
        self.assertEqual(links[('KS1R-15', 'AB1KI')]['quality'], 150)
        self.assertFalse(any(c['asymmetric'] for c in links.values()))

    def test_first_ever_crawl_is_saved(self):
        self.crawler.nodes = {'WS1EC': {'ports': [{'number': 1}]}}
        self.quiet(self.crawler.export_json, 'nodemap.json', merge=True)
        with open('nodemap.json') as f:
            self.assertEqual(list(json.load(f)['nodes']), ['WS1EC'])

    def test_full_crawl_clears_partial(self):
        data = self.export({'nodes': {'VE1BO': {'partial': True, 'ports': []}}},
                           {'VE1BO': {'ports': [{'number': 1}], 'partial': False}}, (), ['VE1BO'])
        self.assertIs(data['nodes']['VE1BO']['partial'], False)

    def test_old_records_are_corrected_without_a_crawl(self):
        data = self.export({'nodes': {
            'WD1F-1': {'info': PBBS_PROMPT, 'type': 'BPQ', 'applications': ['WITH', 'DAYSTAMP']},
            'W1LH-6': {'info': '*** Disconnected from Stream 1', 'type': 'BPQ'},
            'AB1KI-15': {'info': 'BPQ32 AB1KI-15', 'type': 'BPQ', 'applications': ['BBS'],
                         'ports': [{'number': 1}]}}})
        nodes = data['nodes']
        self.assertEqual((nodes['WD1F-1']['type'], nodes['WD1F-1']['applications']), ('Mailbox', []))
        self.assertEqual(nodes['W1LH-6']['info'], '')
        self.assertEqual(nodes['AB1KI-15']['applications'], ['BBS'])
        self.assertEqual(nodes['AB1KI-15']['crawl_successes'], 1)

    def test_two_nodes_sharing_a_call_stay_separate(self):
        # Older records have no banner_ssid
        for extra in ({'banner_ssid': 'WD1O-15'}, {}):
            data = self.export(
                {'nodes': {'WD1O-15': dict(alias='KNXSTG', **extra)}},
                {'WD1O-14': {'alias': 'CMBWBK', 'banner_ssid': 'WD1O-14'}}, (), ['WD1O-14'])
            self.assertEqual({k: v['alias'] for k, v in data['nodes'].items()},
                             {'WD1O-15': 'KNXSTG', 'WD1O-14': 'CMBWBK'})
            self.assertEqual(data['crawl_info']['nodes_crawled_this_run'], ['WD1O-14'])

    def test_shared_call_keeps_each_nodes_links_and_dates(self):
        data = self.export(
            {'nodes': {'WD1O-15': {'alias': 'KNXSTG', 'last_seen': '2026-08-21 01:00:00'}, 'K1NYY-15': {}},
             'connections': [{'from': 'WD1O', 'to': 'K1NYY', 'quality': 200}]},
            # A crawl files its first WD1O under the bare call
            {'WD1O': {'alias': 'CMBWBK', 'banner_ssid': 'WD1O-14'}},
            [{'from': 'WD1O', 'to': 'WS1EC', 'quality': 200}], ['WD1O'])
        self.assertEqual({(c['from'], c['to']) for c in data['connections']},
                         {('WD1O-15', 'K1NYY'), ('WD1O-14', 'WS1EC')})
        old, new = data['nodes']['WD1O-15'], data['nodes']['WD1O-14']
        self.assertEqual((old['alias'], old['last_seen'], old['status']),
                         ('KNXSTG', '2026-08-21 01:00:00', 'stale'))
        self.assertFalse(old.get('last_crawled'))
        self.assertEqual(new['status'], 'online')

    def test_shared_call_dials_the_node_the_current_hop_links_to(self):
        self.crawler.loaded_nodes = {
            'WD1O-14': {}, 'WD1O-15': {}, 'KS1R-15': {},
            'WS1EC': {'netrom_ssids': {'WD1O': 'WD1O-14', 'KS1R': 'KS1R-15'},
                      'direct_routes': {'WD1O': {}, 'KS1R': {}}},
            'K1NYY-15': {'netrom_ssids': {'WD1O': 'WD1O-15'}, 'direct_routes': {'WD1O': {}}}}
        self.assertEqual(self.crawler._shared_call_ssid('WS1EC', 'WD1O'), 'WD1O-14')
        self.assertEqual(self.crawler._shared_call_ssid('K1NYY', 'WD1O'), 'WD1O-15')
        self.assertIsNone(self.crawler._shared_call_ssid('WS1EC', 'KS1R'))

    def test_routes_do_not_mix_two_nodes_sharing_a_call(self):
        # Only WD1O-15 hears AB1KI, and WS1EC's WD1O is WD1O-14
        nodes = {
            'WS1EC': {'neighbors': ['WD1O'], 'netrom_ssids': {'WD1O': 'WD1O-14'}},
            'WD1O-14': {'neighbors': ['N1QFY']}, 'WD1O-15': {'neighbors': ['AB1KI']},
            'N1QFY-15': {'neighbors': ['AB1KI']}, 'AB1KI-15': {'neighbors': ['K1WJY']}, 'K1WJY-10': {}}
        self.crawler.loaded_nodes = nodes
        self.crawler._resolve_ssid_consensus(nodes)
        route = ['WD1O', 'N1QFY', 'AB1KI']
        self.assertEqual(self.crawler._find_alternate_path('K1WJY'), route)
        self.assertEqual(self.crawler._find_path_to_node('K1WJY', nodes), route)
        # And the -c route, up to the point where it would connect
        with open('nodemap.json', 'w') as f:
            json.dump({'nodes': nodes, 'connections': []}, f)
        crawler = self.new_crawler()
        crawler.cli_forced_ssids = {'K1WJY': 'K1WJY-10'}
        tried = []
        crawler._connect_to_node = lambda path: tried.append(path)
        self.quiet(crawler.crawl_network, forced_target='K1WJY')
        self.assertEqual(tried[0], route + ['K1WJY-10'])

    def test_old_record_filed_under_an_application_ssid_is_updated(self):
        data = self.export(
            {'nodes': {'W1DTX-4': {'alias': 'DTX'}}},
            {'W1DTX-7': {'alias': 'DTX', 'banner_ssid': 'W1DTX-7'}}, (), ['W1DTX-7'])
        self.assertEqual(list(data['nodes']), ['W1DTX-4'])


def node_map(start, nodes, links=(), crawled=(), offset=-300, **extra):
    return dict({'nodes': nodes, 'connections': [{'from': a, 'to': b, 'quality': 200} for a, b in links],
                 'crawl_info': {'start_node': start, 'nodes_crawled_this_run': list(crawled),
                                'utc_offset_minutes': offset}}, **extra)


class MergeTest(NodemapTest):
    """Maps crawled from different nodes, combined into one."""

    def merge(self, *maps):
        names = []
        for i, data in enumerate(maps):
            names.append('map{}.json'.format(i))
            with open(names[-1], 'w') as f:
                json.dump(data, f)
        os.replace(names[0], 'nodemap.json')
        self.assertEqual(self.quiet(self.new_crawler().merge_files, names[1:]), len(names) - 1)
        with open('nodemap.json') as f:
            return json.load(f)

    def links(self, data):
        return sorted((c['from'], c['to']) for c in data['connections'])

    OLD = {'alias': 'BURG', 'last_crawled': '2026-08-21 10:00:00', 'last_seen': '2026-08-21 10:00:00',
           'neighbors': ['KC1JMH'], 'gridsquare': 'FN53CT', 'hop_distance': 2, 'successful_path': ['KC1JMH']}
    NEW = {'alias': 'BURG', 'last_crawled': '2026-12-30 10:00:00', 'last_seen': '2026-12-30 10:00:00',
           'neighbors': ['WD1O'], 'gridsquare': None, 'hop_distance': 1, 'successful_path': []}

    def test_newest_crawl_wins_whichever_file_it_is_in(self):
        old = node_map('WS1EC', {'KS1R-15': dict(self.OLD)}, [('KS1R', 'KC1JMH')])
        new = node_map('WD1O', {'KS1R-15': dict(self.NEW)}, [('KS1R', 'WD1O')])
        for maps in ((old, new), (new, old)):
            data = self.merge(*maps)
            node = data['nodes']['KS1R-15']
            self.assertEqual(node['neighbors'], ['WD1O'])          # the dead neighbor is gone
            self.assertEqual(node['last_crawled'], '2026-12-30 10:00:00')
            self.assertEqual(node['gridsquare'], 'FN53CT')         # a gap is still filled
            self.assertEqual(self.links(data), [('KS1R', 'WD1O')])
        self.assertEqual(self.merge(old, new)['nodes']['KS1R-15']['hop_distance'], 2)  # ours, not theirs

    def test_merge_option_takes_several_files_and_does_not_crawl(self):
        for name in ('a.json', 'b.json'):
            with open(name, 'w') as f:
                json.dump(node_map('WS1EC', {name[0].upper() + '1AA-1': {}}), f)
        argv, sys.argv = sys.argv, ['nodemap.py', '-m', 'a.json', 'b.json']
        crawl = nodemap.NodeCrawler.crawl_network
        nodemap.NodeCrawler.crawl_network = lambda *a, **k: self.fail('started a crawl')
        try:
            self.quiet(nodemap.main)
        finally:
            sys.argv, nodemap.NodeCrawler.crawl_network = argv, crawl
        with open('nodemap.json') as f:
            self.assertEqual(sorted(json.load(f)['nodes']), ['A1AA-1', 'B1AA-1'])

    def test_each_file_adds_its_part_of_the_network(self):
        south = node_map('WS1EC', {'WS1EC': {'last_crawled': '2026-12-30 10:00:00'}}, [('WS1EC', 'WD1O')], ['WS1EC'])
        north = node_map('AB1KI', {'AB1KI-15': dict(self.NEW), 'K1WJY-10': {}}, [('AB1KI', 'K1WJY')], ['AB1KI-15'])
        data = self.merge(south, north)
        self.assertEqual(sorted(data['nodes']), ['AB1KI-15', 'K1WJY-10', 'WS1EC'])
        self.assertEqual(self.links(data), [('AB1KI', 'K1WJY'), ('WS1EC', 'WD1O')])
        self.assertEqual(data['crawl_info']['nodes_crawled_this_run'], ['AB1KI-15', 'WS1EC'])
        self.assertNotIn('hop_distance', data['nodes']['AB1KI-15'])
        self.assertEqual(data, self.merge(data, north))            # again changes nothing

    def test_shared_call_signs_stay_apart(self):
        ours = node_map('WS1EC', {'WD1O-14': {'alias': 'CMBWBK', 'banner_ssid': 'WD1O-14'}}, [('WD1O', 'WS1EC')])
        theirs = node_map('K1NYY', {'WD1O': {'alias': 'KNXSTG', 'banner_ssid': 'WD1O-15'}}, [('WD1O', 'K1NYY')])
        data = self.merge(ours, theirs)
        self.assertEqual(sorted((k if '-' in k else v['banner_ssid'], v['alias']) for k, v in data['nodes'].items()),
                         [('WD1O-14', 'CMBWBK'), ('WD1O-15', 'KNXSTG')])
        self.assertEqual(sorted(t for _, t in self.links(data)), ['K1NYY', 'WS1EC'])
        self.assertEqual(len({f for f, _ in self.links(data)}), 2)

    def test_times_from_a_node_set_to_utc(self):
        # 13:00 UTC is 08:00 Eastern, so ours at 10:00 is the newer one
        ours = node_map('WS1EC', {'KS1R-15': dict(self.NEW, alias='OURS')})
        theirs = node_map('AB1KI', {'KS1R-15': dict(self.NEW, alias='THEIRS', last_crawled='2026-12-30 13:00:00')},
                          offset=0)
        self.assertEqual(self.merge(ours, theirs)['nodes']['KS1R-15']['alias'], 'OURS')

    def test_another_nodes_map_does_not_supply_our_paths(self):
        with open('nodemap.json', 'w') as f:
            json.dump(node_map('AB1KI', {'KS1R-15': dict(self.OLD)}, path_history={'KS1R': []}), f)
        data = self.quiet(self.crawler._load_existing_data, 'nodemap.json')
        self.assertNotIn('path_history', data)
        self.assertNotIn('successful_path', data['nodes']['KS1R-15'])


class OwnNodeTest(NodemapTest):

    def test_node_sharing_its_call_uses_its_own_record_and_ports(self):
        # The first place looked, so a real node's own config is not found
        os.makedirs('linbpq')
        os.makedirs('utilities')
        with open('linbpq/bpq32.cfg', 'w') as f:
            f.write('SIMPLE\nNODECALL=WD1O-14\n')
        os.chdir('utilities')
        crawler = self.quiet(nodemap.NodeCrawler, port=8010, resolve_locations=False)
        self.assertEqual((crawler.callsign, crawler.own_ssid), ('WD1O', 'WD1O-14'))
        nodes = {'WD1O-15': {'neighbors': ['AB1KI'], 'heard_on_ports': [['N1QFY', 5]]},
                 'WD1O-14': {'neighbors': ['N1QFY'], 'heard_on_ports': [['N1QFY', 1]]},
                 'N1QFY-15': {'neighbors': ['AB1KI'], 'heard_on_ports': [['AB1KI', 2]]}, 'AB1KI-15': {}}
        crawler.loaded_nodes = nodes
        crawler._load_node_ports(nodes)
        self.assertEqual(crawler._find_alternate_path('AB1KI'), ['N1QFY'])
        self.assertEqual(crawler._find_path_to_node('AB1KI', nodes), ['N1QFY'])
        self.assertEqual(crawler.node_route_ports['WD1O'], {'N1QFY': 1})
        self.assertEqual(crawler.node_route_ports['N1QFY'], {'AB1KI': 2})


if __name__ == '__main__':
    unittest.main()
