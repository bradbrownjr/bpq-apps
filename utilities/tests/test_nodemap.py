#!/usr/bin/env python3
"""Tests for nodemap.py. No radio, network or node needed.

Run from the repo root:  python3 -m unittest discover -s utilities/tests
"""

import contextlib
import getpass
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

    def strftime(self, style, at=None):
        return real_time.strftime(style, at or real_time.localtime(self.time()))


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
    return BPQ.get(command.replace(' V', ''), '')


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

    def test_link_dropped_during_nodes_keeps_heard_lists_and_info(self):
        # N1QFY-15, 2027-01-01
        def reply(command):
            return '*** Disconnected from Stream 1\r\n' if command == 'NODES' else bpq(command)
        node = FakeNode(reply)
        record = self.crawl('KS1R-15', node)
        self.assertEqual(node.sent, ['?', 'PORTS', 'ROUTES V', 'MHEARD 1', 'INFO', 'NODES', 'BYE'])
        self.assertIs(record['partial'], True)
        self.assertEqual((record['neighbors'], record['heard_on_ports']), (['KC1JMH'], [('KC1JMH', 1)]))
        self.assertIn('Phippsburg', record['info'])
        self.assertEqual(record['gridsquare'].upper(), 'FN53CT')
        self.assertNotCrawled('KS1R', answered=True)

    def test_link_dropped_between_heard_lists_keeps_the_old_neighbors(self):
        def reply(command):
            if command == 'PORTS':
                return 'BURG:KS1R-15} Ports\r\n  1 145.01 MHz @ 1200 Baud\r\n  2 433.300 MHz @ 1200 Baud\r\n'
            return '*** Disconnected from Stream 1\r\n' if command == 'MHEARD 2' else bpq(command)
        record = self.crawl('KS1R-15', FakeNode(reply))
        self.assertNotIn('neighbors', record)
        data = self.export({'nodes': {'KS1R-15': {'ports': [{'number': 1}], 'neighbors': ['N1QFY'],
                                                  'own_aliases': {'BURG': 'KS1R-15'}}}},
                           {'KS1R-15': record})
        self.assertEqual(data['nodes']['KS1R-15']['neighbors'], ['N1QFY'])
        self.assertEqual(data['nodes']['KS1R-15']['own_aliases'], {'BURG': 'KS1R-15'})

    # N1QFY-15's reply on 2027-01-01, with this node's name
    DAMAGED = 'BURG:KS1R-15} Heard List for Port 1\r\nKC1JM   00:08:1 \r\nWD1O-2     00:12:24:19    \r\n'

    def crawl_damaged(self, times):
        """Crawl a node whose heard list is damaged the first `times` times."""
        replies = [self.DAMAGED] * times
        node = FakeNode(lambda command: replies.pop(0) if command == 'MHEARD 1' and replies else bpq(command))
        return node, self.crawl('KS1R-15', node)

    def test_damaged_heard_list_is_asked_for_again(self):
        node, record = self.crawl_damaged(1)
        self.assertEqual(node.sent, ['?', 'PORTS', 'ROUTES V', 'MHEARD 1', 'MHEARD 1', 'INFO', 'NODES'])
        self.assertEqual((record['neighbors'], record['partial']), (['KC1JMH'], False))
        self.assertIn('KS1R', self.crawler.freshly_crawled)
        self.assertEqual([call for call, _, _ in self.crawler.heard_lists[('KS1R', 1)]], ['KC1JMH-15'])

    def test_heard_list_damaged_twice_keeps_the_old_one(self):
        node, record = self.crawl_damaged(2)
        self.assertEqual(node.sent.count('MHEARD 1'), 2)
        self.assertEqual(node.sent[-2:], ['INFO', 'NODES'])
        self.assertNotIn('neighbors', record)
        self.assertEqual(self.crawler.connections, [])
        self.assertNotIn(('KS1R', 1), self.crawler.heard_lists)     # says nothing about who is silent
        self.assertNotCrawled('KS1R', answered=True)
        data = self.export({'nodes': {'KS1R-15': {'ports': [{'number': 1}], 'neighbors': ['KC1JMH', 'N1QFY'],
                                                  'heard_on_ports': [['KC1JMH', 1], ['N1QFY', 1]]},
                                      'N1QFY-15': {'ports': [{'number': 1}]}},
                            'connections': [{'from': 'KS1R', 'to': 'N1QFY', 'quality': 200}]},
                           {'KS1R-15': record})
        saved = data['nodes']['KS1R-15']
        self.assertEqual((saved['neighbors'], saved['partial']), (['KC1JMH', 'N1QFY'], True))
        self.assertIn('BBS', saved['applications'])
        self.assertEqual([(c['from'], c['to']) for c in data['connections']], [('KS1R', 'N1QFY')])

    def test_what_counts_as_damage(self):
        head = 'BURG:KS1R-15} Heard List for Port 1\r\n'
        for line in ('KC1JMH-7   00:02:14:46    ', 'WW6Q-7     05:10:16:53  7.1028  ', 'CAL***     40:14:29:34    via N1DP-7*',
                     'KX1zMA-15  00:13:25:19    ', 'KP3FT-4    145:04:27:31  7.1047  FN43',
                     'WS1EC-15  0:00:00:00', ''):
            self.assertIsNone(nodemap._heard_damage(head + line + '\r\n'), line)
        for line in ('KC1JM   00:08:1 ', 'KC1JMH-7   00:02:14:', 'KC1JMH-7   00:02:14:46KS1R-15', '02:14:46'):
            self.assertEqual(nodemap._heard_damage(head + line + '\r\n'), line.strip())
        self.assertIsNone(nodemap._heard_damage(''))

    EVERYTHING = ['?', 'PORTS', 'ROUTES V', 'MHEARD 1', 'INFO', 'NODES', 'BYE']

    def crawl_saved(self, reply=bpq, hours=0, overwrite=False, **options):
        """Run -c KS1R-15 against nodemap.json, save, and let hours go by. Returns what was sent."""
        node = FakeNode(reply)
        crawler = self.quiet(nodemap.NodeCrawler, callsign='WS1EC', port=8010, max_hops=0,
                             resolve_locations=False, **options)
        crawler.callsign = 'WS1EC'
        crawler.ask_everything = crawler.ask_everything or overwrite
        crawler._connect_to_node = lambda _path: node
        crawler.given_route = ['WD1O-14']
        crawler.cli_forced_ssids = {'KS1R': 'KS1R-15'}
        self.quiet(crawler.crawl_network, forced_target='KS1R')
        self.quiet(crawler.export_json, merge=True)
        with open('nodemap.json') as f:
            self.saved = json.load(f)['nodes']['KS1R-15']
        FakeClock.offset += hours * 3600
        return node.sent

    def start_map(self):
        with open('nodemap.json', 'w') as f:
            json.dump({'nodes': {'WD1O-14': {'ports': [{'number': 1}]}}, 'connections': []}, f)

    def test_second_crawl_soon_after_asks_only_for_what_changes(self):
        self.start_map()
        self.assertEqual(self.crawl_saved(hours=1), self.EVERYTHING)
        first = self.saved
        self.assertEqual(self.crawl_saved(hours=6), ['?', 'ROUTES V', 'MHEARD 1', 'BYE'])
        for field in ('ports', 'info', 'own_aliases', 'seen_aliases', 'gridsquare', 'type', 'applications',
                      'alias', 'neighbors', 'asked', 'partial'):
            self.assertEqual(self.saved[field], first[field], field)
        # 7 hours after the first: the age counts from when it was asked
        self.assertEqual(self.crawl_saved(hours=18), ['?', 'ROUTES V', 'MHEARD 1', 'NODES', 'BYE'])
        self.assertEqual(self.crawl_saved(), self.EVERYTHING)

    def test_crawl_after_a_dropped_one_asks_for_the_rest(self):
        self.start_map()
        self.assertEqual(self.crawl_saved(
            lambda c: '*** Disconnected from Stream 1\r\n' if c == 'NODES' else bpq(c)), self.EVERYTHING)
        self.assertIs(self.saved['partial'], True)
        self.assertEqual(self.crawl_saved(), ['?', 'ROUTES V', 'MHEARD 1', 'NODES', 'BYE'])
        self.assertIs(self.saved['partial'], False)
        self.assertEqual(self.saved['own_aliases'], {'BURG': 'KS1R-15'})

    def test_everything_is_asked_again_when_it_should_be(self):
        self.start_map()
        self.crawl_saved()
        self.assertEqual(self.crawl_saved(crawl_mode='reaudit'), self.EVERYTHING)
        self.assertEqual(self.crawl_saved(overwrite=True), self.EVERYTHING)
        changed = lambda c: bpq(c).replace('BBS CHAT', 'BBS RMS CHAT') if c == '?' else bpq(c)
        self.assertEqual(self.crawl_saved(changed), self.EVERYTHING)
        other = lambda c: bpq(c).replace('BURG:KS1R-15}', 'BURG:KS1R-14}')
        self.assertEqual(self.crawl_saved(other), self.EVERYTHING)

    def test_silent_node_is_a_failure(self):
        self.assertIsNone(self.crawl('K1WJY-10', FakeNode(lambda command: '')))
        self.assertNotCrawled('K1WJY')

    def test_mailbox_has_no_applications(self):
        record = self.crawl('WD1F-1', FakeNode(
            lambda command: PBBS_HELP if command == '?' else PBBS_PROMPT))
        self.assertEqual(record['type'], 'Mailbox')
        self.assertEqual(record['applications'], [])
        self.assertIn('WD1F', self.crawler.freshly_crawled)

    def test_winlink_gateway_is_left_alone(self):
        # K1WJY-10, live session 2026-12-31. It took PORTS for a password.
        greeting = '[WL2K-5.0-B2FWIHJM$]\r\n;PQ: 53594215\r\nCMS via K1WJY >\r\n'
        for early in (True, False):         # greeting out before "?" is sent, or after
            self.crawler = self.new_crawler()
            node = FakeNode(lambda command: '' if early else greeting)

            def fake(path):
                self.crawler.greeting = greeting if early else ''
                return node
            self.crawler._connect_to_node = fake
            self.quiet(self.crawler.crawl_node, 'K1WJY-10', path=['AB1KI'])
            self.assertEqual(node.sent, ['BYE'] if early else ['?', 'BYE'])
            record = [n for k, n in self.crawler.nodes.items() if k.startswith('K1WJY')][0]
            self.assertEqual((record['type'], record['applications'], record['partial']), ('Gateway', ['RMS'], False))
            self.assertIn('Winlink gateway', record['info'])
            self.assertIn('K1WJY', self.crawler.freshly_crawled)

    def test_last_seen_follows_heard_lists_and_connects(self):
        # AB1KI's heard list and our connects to KS1R, 2026-12-31
        old = '2026-08-21 01:01:26'
        def saved(**more):
            return dict({'type': 'BPQ', 'status': 'stale', 'last_seen': old, 'crawl_attempts': 1}, **more)
        def heard(command):
            if command == 'MHEARD 1':
                return ('KNX:AB1KI-15} Heard List for Port 1\r\nW1LH-6     00:00:11:47    \r\n'
                        'W1ZE       00:00:01:00    \r\nVE1BO-1    03:00:00:00    \r\n')
            return bpq(command)
        nodes = {'W1LH-6': saved(status='unreachable', consecutive_failures=1), 'KS1R-15': saved(),
                 'W1ZE-1': saved(), 'VE1BO': saved(), 'N1QFY-15': saved()}
        self.crawler.link_tests = {'KS1R>AB1KI': [{'at': nodemap._now(), 'port': 1, 'ok': False}],
                                   'KS1R>N1QFY': [{'at': nodemap._now(), 'port': 1, 'ok': False}]}
        self.crawler.loaded_nodes = nodes
        self.crawl('AB1KI-15', FakeNode(heard))
        with open('nodemap.json', 'w') as f:
            json.dump({'nodes': nodes, 'connections': []}, f)
        self.quiet(self.crawler.export_json, 'nodemap.json', merge=True)
        with open('nodemap.json') as f:
            after = json.load(f)['nodes']
        for key in ('W1LH-6', 'KS1R-15', 'VE1BO'):
            self.assertEqual(after[key]['status'], 'recent', key)
            self.assertGreater(after[key]['last_seen'], old)
        for key in ('W1ZE-1', 'N1QFY-15'):      # heard as a user, and a connect that failed
            self.assertEqual((after[key]['status'], after[key]['last_seen']), ('stale', old))

    def test_x1j4_menu_is_not_a_list_of_applications(self):
        # W1LH-6, live session 2026-12-31
        reply = ('CAL:W1LH-6} Invalid Command - Choose from :\r\n'
                 'Connect CQ Bye Help Info Nodes Routes Talk Stats Host BBS DXcluster MHeard \r\n'
                 'Users Quit IProute ARP Adc \r\n')
        commands, applications = self.crawler._parse_commands(reply)
        self.assertEqual(applications, [])
        self.assertEqual((commands[0], commands[-1]), ('Connect', 'Adc'))
        saved = {'commands': ['CAL:W1LH-6}', 'Invalid', 'Command', 'Choose', 'Connect', 'BBS'],
                 'applications': ['Invalid', 'Command', 'Choose', 'BBS', 'DXcluster']}
        self.crawler._tidy_record(saved)
        self.assertEqual((saved['applications'], saved['commands']), ([], ['CAL:W1LH-6}', 'Connect', 'BBS']))

    def test_our_own_call_is_not_a_node_heard(self):
        self.crawler.username = 'kc1jmh'
        self.crawler.last_heard = {'KC1JMH': 0, 'W1LH': 0}
        old = '2026-08-26 10:26:27'
        for key, status in (('KC1JMH-15', 'stale'), ('W1LH-6', 'online')):
            node = self.crawler._apply_temporal_fields(key, {'last_seen': old})
            self.assertEqual((node['status'], node['last_seen'] == old), (status, status == 'stale'))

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
        node = SlowNode(bpq, lambda command: 400 if command == 'ROUTES V' else 5)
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
        node = FakeNode(lambda command: '' if command == 'ROUTES V' else bpq(command))
        record = self.crawl('KS1R-15', node)
        self.assertIs(record['partial'], True)
        self.assertEqual(len(record['ports']), 2)
        self.assertNotIn('KS1R', self.crawler.freshly_crawled)
        self.assertEqual(node.sent[-2:], ['ROUTES V', 'BYE'])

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


class FakeNetwork(object):
    """A telnet connection into a small packet network.

    nodes: {call: {command: reply}}. links: {(from, connect command): to},
    where to is a call, or the text the node answers when it cannot connect.
    """

    def __init__(self, nodes, links, start='WS1EC-15'):
        self.nodes, self.links, self.start = nodes, links, start
        self.log = []
        self.logins = 0

    def Telnet(self, *_args):
        self.logins += 1
        return FakeSession(self)


class FakeSession(object):

    def __init__(self, network):
        self.network = network
        self.at = network.start
        self.back = None             # where S ("stay") returns to
        self.pending = 'user:'
        self.stage = 'login'
        self.sock = self

    def settimeout(self, _seconds):
        pass

    def write(self, data):
        command = data.decode().strip()
        if self.stage != 'node':
            # As BPQ does it: a wrong name or password is asked for again
            if self.stage == 'login':
                self.stage, self.pending = ('password', 'password:') if command == 'TEST' else ('login', 'user:')
            else:
                self.stage, self.pending = ('node', 'de WS1EC-15>') if command == 'test' else ('password', 'password:')
            return
        self.network.log.append((self.at, command))
        prompt = 'NODE:{}}} '.format(self.at)
        if command == 'BYE':
            if self.back:
                self.at, self.back = self.back, None
                self.pending += 'Returned to Node NODE:{}\r\n'.format(self.at)
            return
        if command.startswith('C '):
            # A link given without "!" works with it too. One given with it
            # only works that way, and "C CALL" is the node's own route.
            stay = command.endswith(' S')
            command = command[:-2] if stay else command
            links = self.network.links
            to = links.get((self.at, command), links.get(
                (self.at, command.replace('!', '')), 'Failure with ' + command.split()[-1].strip('!')))
            self.back = self.at if stay else None
            if to is None:
                return
            if callable(to):
                return to(self)
            if to in self.network.nodes:
                self.pending += '{}Connected to {}\r\n'.format(prompt, to)
                self.at = to
                self.pending += self.network.nodes[to].get('welcome', '')
            else:
                self.pending += '{}{}\r\n'.format(prompt, to)
            return
        node = self.network.nodes[self.at]
        self.pending += node.get(command, node.get('ROUTES', '') if command == 'ROUTES V' else '')

    def read_very_eager(self):
        data, self.pending = self.pending.encode(), ''
        return data

    def read_until(self, _text, timeout=None):
        return self.read_very_eager()

    def close(self):
        pass


def bpq_node(call, routes='', heard='', nodes=''):
    prompt = 'NODE:{}}} '.format(call)
    return {
        '?': prompt + 'BBS CONNECT BYE INFO NODES PORTS ROUTES USERS MHEARD\r\n',
        'PORTS': prompt + 'Ports\r\n  1 145.01 MHz @ 1200 Baud\r\n',
        'NODES': prompt + 'Nodes\r\n' + nodes,
        'ROUTES': prompt + 'Routes\r\n' + routes,
        'MHEARD 1': prompt + 'Heard List for Port 1\r\n' + heard,
        'INFO': prompt + 'Test node ' + call + '\r\n',
        # Says "connected to", and must not be taken for the answer to a connect
        'welcome': 'You are now connected to a busy node. Use ? for help\r\n'}


JNOS_MENU = 'Area: kc1jmh Current msg# 0.\r\n?,A,B,C,H,I,J,N,NR,P,X >\r\n'


class NetworkTest(NodemapTest):
    """The real connect code, against simulated nodes."""

    FRESH, OLD = '00:01:00:00', '09:00:00:00'

    def run_network(self, nodes, links, saved=None, mobile=False, target=None, hops=5):
        network = FakeNetwork(nodes, links)
        if saved:
            with open('nodemap.json', 'w') as f:
                json.dump({'nodes': saved, 'connections': []}, f)
        crawler = self.new_crawler()
        crawler.own_ssid = 'WS1EC-15'
        crawler.username, crawler.password = 'TEST', 'test'
        crawler.mobile, crawler.max_hops = mobile, hops
        old, nodemap.telnetlib = nodemap.telnetlib, network
        try:
            if target:
                crawler.cli_forced_ssids = {target.split('-')[0]: target}
            self.output = io.StringIO()
            with contextlib.redirect_stdout(self.output):
                crawler.crawl_network(forced_target=target.split('-')[0] if target else None)
                crawler.export_json('nodemap.json', merge=True)
        finally:
            nodemap.telnetlib = old
        with open('nodemap.json') as f:
            self.saved = json.load(f)
        return crawler, network

    def dials(self, network):
        return [entry for entry in network.log if entry[1].startswith('C ')]

    SAVED = {
        'WS1EC-15': {'type': 'BPQ', 'commands': ['BBS'], 'direct_routes': {'KS1R': {'quality': 200, 'port': 1}},
                     'neighbors': ['KS1R'], 'heard_on_ports': [['KS1R', 1]], 'netrom_ssids': {'KS1R': 'KS1R-15'}},
        'KS1R-15': {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': ['AB1KI', 'N1QFY'],
                    'direct_routes': {'AB1KI': {'quality': 240, 'port': 1}, 'N1QFY': {'quality': 200, 'port': 1}},
                    'heard_on_ports': [['AB1KI', 1], ['N1QFY', 1]]},
        'N1QFY-15': {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': ['AB1KI'],
                     'direct_routes': {'AB1KI': {'quality': 200, 'port': 1}}, 'heard_on_ports': [['AB1KI', 1]]},
        'AB1KI-15': {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': []}}

    def nodes(self, ks1r_heard):
        return {
            'WS1EC-15': bpq_node('WS1EC-15', '> 1 KS1R-15 200 4!\r\n', 'KS1R-15  ' + self.FRESH + '\r\n'),
            'KS1R-15': bpq_node('KS1R-15', heard=ks1r_heard),
            'N1QFY-15': bpq_node('N1QFY-15', heard='AB1KI-2  ' + self.FRESH + '\r\n'),
            'AB1KI-15': bpq_node('AB1KI-15')}

    LINKS = {('WS1EC-15', 'C 1 KS1R-15'): 'KS1R-15', ('KS1R-15', 'C 1 N1QFY-15'): 'N1QFY-15',
             ('N1QFY-15', 'C 1 AB1KI-15'): 'AB1KI-15'}

    def test_refused_hop_goes_on_from_the_same_node(self):
        heard = 'AB1KI-15  {0}\r\nN1QFY-15  {0}\r\n'.format(self.FRESH)
        crawler, network = self.run_network(self.nodes(heard), self.LINKS, self.SAVED, target='AB1KI-15')
        self.assertIn('AB1KI', crawler.freshly_crawled)
        self.assertEqual(network.logins, 1)
        self.assertEqual(self.dials(network), [
            ('WS1EC-15', 'C 1 !KS1R-15'), ('KS1R-15', 'C 1 !AB1KI-15'), ('KS1R-15', 'C AB1KI-15'),
            ('KS1R-15', 'C 1 !N1QFY-15'), ('N1QFY-15', 'C 1 !AB1KI-15')])

    def test_given_route(self):
        # W1DTX is only in KY2D's NODES list, 2026-12-31. A target on the way
        # ends the trip, and no other way is tried when a hop fails.
        keep = dict(self.SAVED)
        keep['KY2D-15'] = {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': ['K1LX'], 'heard_on_ports': [['K1LX', 3]]}
        keep['W1DTX-7'] = {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': ['AB1KI'], 'direct_routes': {'AB1KI': {'quality': 220, 'port': 1}}}
        nodes = dict(self.nodes(''), **{c: bpq_node(c) for c in ('KY2D-15', 'W1DTX-7')})
        links = {('WS1EC-15', 'C KY2D-15'): 'KY2D-15', ('KY2D-15', 'C W1DTX-7'): 'W1DTX-7',
                 ('W1DTX-7', 'C 1 AB1KI-15'): 'AB1KI-15'}
        first = self.new_crawler
        def new_crawler():
            crawler = first()
            crawler.given_route = ['KY2D-15', 'W1DTX-7']
            return crawler
        self.new_crawler = new_crawler
        way = [('WS1EC-15', 'C KY2D-15'), ('KY2D-15', 'C W1DTX-7')]
        for target, more in (('W1DTX-7', []), ('AB1KI-15', [('W1DTX-7', 'C 1 !AB1KI-15')])):
            crawler, network = self.run_network(nodes, links, keep, target=target)
            self.assertIn(target.split('-')[0], crawler.freshly_crawled)
            self.assertEqual(self.dials(network), way + more)
        # The second try works
        answers = ['NODE:W1DTX-7} Failure with AB1KI-15\r\n']
        def second_time(session):
            if answers:
                session.pending += answers.pop()
            else:
                session.at = 'AB1KI-15'
                session.pending += 'NODE:W1DTX-7} Connected to AB1KI-15\r\n'
        crawler, network = self.run_network(
            nodes, {k: second_time if k[0] == 'W1DTX-7' else v for k, v in links.items()},
            keep, target='AB1KI-15')
        self.assertEqual(self.dials(network), way + [('W1DTX-7', 'C 1 !AB1KI-15')] * 2)
        self.assertIn('AB1KI', crawler.freshly_crawled)
        # Known from now on
        self.assertRegex(self.quiet(crawler.paths_report, self.saved['nodes'], 'AB1KI'),
                         r'KY2D-15    C W1DTX-7 +node list +worked')
        del links[('KY2D-15', 'C W1DTX-7')]
        crawler, network = self.run_network(nodes, links, keep, target='AB1KI-15')
        self.assertEqual(self.dials(network), way[:1] + way[1:] * 3)
        self.assertNotIn('AB1KI', crawler.freshly_crawled)

    def test_node_sharing_a_call_is_reached_past_the_other(self):
        # WD1O-15 hangs off W1BKW, and WS1EC links to WD1O-14
        def saved(**links):
            return {'type': 'BPQ', 'commands': ['BBS'], 'neighbors': list(links), 'last_crawled': nodemap._now(),
                    'heard_on_ports': [[b, 1] for b in links], 'netrom_ssids': links,
                    'link_stats': {b: [{'call': c, 'port': 1, 'quality': 200, 'up': True}] for b, c in links.items()}}
        keep = {'WS1EC-15': saved(WD1O='WD1O-14', W1BKW='W1BKW-15'), 'WD1O-14': saved(), 'WD1O-15': saved(),
                'W1BKW-15': saved(WD1O='WD1O-15')}
        heard = {'WS1EC-15': ('WD1O-14', 'W1BKW-15'), 'W1BKW-15': ('WD1O-15',), 'WD1O-14': (), 'WD1O-15': ()}
        nodes = {c: bpq_node(c, heard=''.join('{}  {}\r\n'.format(h, self.FRESH) for h in calls))
                 for c, calls in heard.items()}
        links = {(a, 'C 1 ' + b): b for a, calls in heard.items() for b in calls}
        for target, dials in (('WD1O-15', [('WS1EC-15', 'C 1 !W1BKW-15'), ('W1BKW-15', 'C 1 !WD1O-15')]),
                              ('WD1O-14', [('WS1EC-15', 'C 1 !WD1O-14')])):
            crawler, network = self.run_network(nodes, links, keep, target=target)
            self.assertEqual(self.dials(network), dials)
            self.assertIn(target, crawler.crawled_records | set(crawler.nodes))

    def login(self, answers, silent=False):
        """Log in, typing the answers. Returns (crawler, connection)."""
        crawler = self.new_crawler()
        crawler.silent_mode = silent
        if silent:
            crawler.username, crawler.password = answers
        answers = list(answers)
        old = nodemap.telnetlib, getpass.getpass
        nodemap.telnetlib = FakeNetwork({}, {})
        nodemap.input = getpass.getpass = lambda _prompt: answers.pop(0)
        try:
            return crawler, self.quiet(crawler._connect_to_node, [])
        finally:
            nodemap.telnetlib, getpass.getpass = old
            del nodemap.input

    def test_mistyped_login_is_asked_for_again(self):
        crawler, tn = self.login(['TSET', 'TEST', 'wrong', 'TEST', 'test'])
        self.assertEqual((crawler.username, tn.stage), ('TEST', 'node'))

    def test_failed_login_stops_the_run(self):
        for answers, silent in ((['A', 'B', 'C'], False), (['A', 'test'], True), (['TEST', 'no'], True)):
            with self.assertRaises(SystemExit):
                self.login(answers, silent)

    def test_station_not_heard_for_days_is_not_dialed(self):
        for heard in ('AB1KI-15  {}\r\nN1QFY-15  {}\r\n'.format(self.OLD, self.FRESH),
                      'N1QFY-15  {}\r\nW1ZE-1  {}\r\n'.format(self.FRESH, self.OLD)):
            crawler, network = self.run_network(self.nodes(heard), self.LINKS, self.SAVED, target='AB1KI-15')
            self.assertNotIn(('KS1R-15', 'C 1 !AB1KI-15'), network.log)
            self.assertIn('AB1KI', crawler.freshly_crawled)

    def test_short_heard_list_does_not_rule_a_station_out(self):
        crawler, network = self.run_network(
            self.nodes('N1QFY-15  {}\r\n'.format(self.FRESH)), self.LINKS, self.SAVED, target='AB1KI-15')
        self.assertIn(('KS1R-15', 'C 1 !AB1KI-15'), network.log)

    def test_never_dialed_is_not_a_failure(self):
        nodes = self.nodes('AB1KI-15  {}\r\n'.format(self.OLD))
        saved = json.loads(json.dumps(self.SAVED))
        saved['KS1R-15']['direct_routes'].pop('N1QFY')
        saved['KS1R-15']['neighbors'] = ['AB1KI']
        crawler, network = self.run_network(nodes, self.LINKS, saved, target='AB1KI-15')
        self.assertEqual(len(self.dials(network)), 1)
        self.assertIn('last heard it 9 days ago', self.output.getvalue())
        self.assertEqual(crawler.node_history.get('AB1KI', {}).get('consecutive_failures', 0), 0)
        self.assertEqual(crawler.failed, {'AB1KI'})

    def test_no_answer_does_not_reuse_the_connection(self):
        links = dict(self.LINKS)
        links[('KS1R-15', 'C 1 AB1KI-15')] = None
        heard = 'AB1KI-15  {0}\r\nN1QFY-15  {0}\r\n'.format(self.FRESH)
        crawler, network = self.run_network(self.nodes(heard), links, self.SAVED, target='AB1KI-15')
        self.assertEqual(network.logins, 2)
        self.assertIn('AB1KI', crawler.freshly_crawled)

    def test_station_heard_through_a_digipeater(self):
        nodes = {'WS1EC-15': bpq_node('WS1EC-15', heard='K1WJY-10  {}    via W1KRP-7*\r\n'.format(self.FRESH)),
                 'K1WJY-10': bpq_node('K1WJY-10')}
        self.run_network(nodes, {})
        own = [n for k, n in self.saved['nodes'].items() if k.startswith('WS1EC')][0]
        self.assertEqual(own['neighbors'], [])
        self.assertEqual(own['heard_via']['K1WJY'], {'call': 'K1WJY-10', 'port': 1, 'digis': ['W1KRP-7']})
        crawler, network = self.run_network(
            nodes, {('WS1EC-15', 'C 1 K1WJY-10 V W1KRP-7'): 'K1WJY-10'}, target='K1WJY-10')
        self.assertIn('K1WJY', crawler.freshly_crawled)

    def test_own_routes_beat_another_nodes_port_number(self):
        # WS1EC reaches W1BKW on port 8. KC1JMH hears it on its own port 1.
        saved = {'WS1EC-15': {'type': 'BPQ', 'commands': ['BBS'], 'direct_routes': {
                     'W1BKW': {'quality': 192, 'port': 8, 'ports': [{'port': 8, 'quality': 192}]}}},
                 'KC1JMH-15': {'neighbors': ['W1BKW'], 'heard_on_ports': [['W1BKW', 1]]}, 'W1BKW-15': {}}
        nodes = {'WS1EC-15': bpq_node('WS1EC-15'), 'W1BKW-15': bpq_node('W1BKW-15')}
        _, network = self.run_network(nodes, {('WS1EC-15', 'C 8 W1BKW-15'): 'W1BKW-15'}, saved, target='W1BKW-15')
        self.assertEqual(self.dials(network), [('WS1EC-15', 'C 8 !W1BKW-15')])

    def test_used_digipeaters(self):
        self.assertEqual(nodemap._used_digis('W1KRP-7,N1DP-7*,X'), ['W1KRP-7', 'N1DP-7'])
        self.assertEqual(nodemap._used_digis('W1KRP-7'), [])

    # KC1UIX-3, live session 2026-12-30, some lines left out
    KC1UIX = {
        'welcome': '[JNOS-2.0r-rc-B1FHIM$]\r\n>\r\n',
        '?': 'Aliases: BOFH DX GAMES WX\r\nMail   : Area Kill List Read Send Verbose\r\n'
             'General: ?-Help Bye CONVers Finger Help Info IHeard\r\n'
             '         IProute Jheard Mbox Operator Xpert\r\n\r\n>\r\n',
        'P': 'Available AX.25 Ports:\r\nCUMB-ME:  AXUDP link to WS1EC EOC node in Windham, ME\r\n'
             'KROH-UX:  AIXP link to N3FUD in PA\r\nWALL-ME:  AXIP link to W1BKW node in Peru, ME\r\n'
             'vhf    :  vhf 145.010 - 1200 baud port\r\n'
             'Available HFDD Ports:\r\nAvailable VARA Ports:\r\n\r\n>\r\n',
        'N': 'CCEMA:WS1EC-15    CCERMS:WS1EC-10   CLMNOD:K3CLM-7\r\n*** 83 nodes displayed\r\n>\r\n',
        'NR': 'Routes :\r\n   Neighbour             Port  Qual Obs Dest Tries Retries Perc  (I)rtt\r\n'
              '>  CCEMA:WS1EC-15  (BPQ) CUMB-ME 203 5/B    6 47    0       100 % 4233953340\r\n'
              '    NCPA:N3FUD-7         KROH-UX 202 5/B   21 26    55       32 %\r\n'
              '  BKWNDE:W1BKW-15        WALL-ME 203 5/B    6 0     3         0 %\r\n\r\n>\r\n',
        # The layout is from the full list. No station had been heard on vhf.
        'J vhf': 'Interface  Station   Time since send  Pkts sent\r\n'
                 'vhf        KC1UIX        0:00:07:01         53\r\n'
                 'Station   Time since heard Pkts rcvd : Station   Time since heard Pkts rcvd\r\n'
                 'W1BKW-15      0:00:00:00        807  : W1BKW-6       0:03:55:09          4\r\n>\r\n',
        'I': 'JNOS version 2.0r-rc (Linux)\r\n\x1b[32;40mThis Linux system\r\n'
             'Kennebunk, Maine USA FN43SI\x1b[0m\r\nMore(N=no)? ',
        '': '>\r\n'}

    def test_jnos(self):
        nodes = {
            'WS1EC-15': bpq_node('WS1EC-15', '> 1 KC1UIX-3 192 1!\r\n', 'KC1UIX-3  ' + self.FRESH + '\r\n'),
            'KC1UIX-3': self.KC1UIX}
        started = nodemap.time.time()
        crawler, network = self.run_network(nodes, {('WS1EC-15', 'C 1 KC1UIX-3'): 'KC1UIX-3'})
        self.assertEqual([c for at, c in network.log if at == 'KC1UIX-3'][:8],
                         ['?', 'P', 'NR', 'J vhf', 'I', '', 'N', 'C vhf W1BKW-15'])
        self.assertLess(nodemap.time.time() - started, 330)     # W1BKW never answers
        record = [n for k, n in self.saved['nodes'].items() if k.startswith('KC1UIX')][0]
        self.assertEqual((record['type'], record['gridsquare'].upper()), ('JNOS', 'FN43SI'))
        self.assertEqual(record['info'], 'JNOS version 2.0r-rc (Linux)\nThis Linux system\nKennebunk, Maine USA FN43SI')
        self.assertEqual(record['applications'], ['BBS', 'BOFH', 'DX', 'GAMES', 'WX'])
        self.assertEqual((record['commands'][0], record['commands'][-1]), ('Area', 'Xpert'))
        self.assertEqual([(p['port_type'], p['frequency']) for p in record['ports']],
                         [('ip', None), ('ip', None), ('ip', None), ('rf', 145.01)])
        self.assertEqual(record['routes'], {'WS1EC': 203, 'N3FUD': 202, 'W1BKW': 203})
        self.assertEqual({k: v['port'] for k, v in record['direct_routes'].items()}, {'WS1EC': 1, 'N3FUD': 2})
        self.assertEqual(record['neighbors'], ['W1BKW'])
        self.assertIn('CCEMA', record['seen_aliases'])
        self.assertEqual(crawler._hop_kind('KC1UIX'), 'JNOS')
        self.assertIn('Asking for its neighbors', self.output.getvalue())

    def test_jnos_heard_list_with_nothing_in_it(self):
        reply = self.KC1UIX['J vhf'].replace('\r', '')
        self.assertEqual(self.crawler._jnos_heard(reply[:reply.index('W1BKW')], 4), 'Heard List for Port 4\n')

    def test_node_without_ports_or_port_numbers(self):
        prompt = 'CAL:W1LH-6} '
        w1lh = {'?': prompt + 'Connect Info Nodes Routes Users MHeard Bye ADC\r\n',
                'NODES': prompt + 'Nodes:\r\nKNXABN:AB1KI-15\r\n',
                'ROUTES': prompt + 'Routes:\r\n> 0 KNXABN:AB1KI-15 10 4\r\n',
                'MHEARD': prompt + 'Callsign    Pkts   Port  Time      Dev.   dBm   Type\r\n'
                                   'AB1KI-15    4553   0     0:5:3     2.9    -40   Node\r\n',
                'INFO': prompt + 'Cooper Hill\r\n'}
        nodes = {'WS1EC-15': bpq_node('WS1EC-15', '> 1 W1LH-6 192 1!\r\n', 'W1LH-6  ' + self.FRESH + '\r\n'),
                 'W1LH-6': w1lh, 'AB1KI-15': bpq_node('AB1KI-15')}
        crawler, network = self.run_network(nodes, {
            ('WS1EC-15', 'C 1 W1LH-6'): 'W1LH-6', ('W1LH-6', 'C AB1KI-15'): 'AB1KI-15'})
        self.assertNotIn(('W1LH-6', 'PORTS'), network.log)
        self.assertIn('AB1KI', crawler.freshly_crawled)
        self.assertEqual(network.logins, 1)             # AB1KI was next, past W1LH

    def test_mobile_maps_what_it_hears_and_leaves_itself_out(self):
        heard = 'KS1R-2  {0}\r\nKS1R-15  {0}\r\nN1QFY-15  {0}\r\n'.format(self.FRESH)
        nodes = {'WS1EC-15': bpq_node('WS1EC-15', heard=heard),          # nothing in ROUTES yet
                 'KS1R-15': bpq_node('KS1R-15', '> 1 WS1EC-15 200 4\r\n> 1 N1QFY-15 200 4\r\n',
                                     'WS1EC-15  {0}\r\nN1QFY-15  {0}\r\n'.format(self.FRESH),
                                     'CCEMA:WS1EC-15\r\n'),
                 'N1QFY-15': bpq_node('N1QFY-15')}
        links = {('WS1EC-15', 'C 1 KS1R-15'): 'KS1R-15', ('WS1EC-15', 'C 1 N1QFY-15'): 'N1QFY-15'}
        crawler, network = self.run_network(nodes, links, mobile=True, hops=1)
        self.assertEqual(crawler.freshly_crawled, {'KS1R', 'N1QFY'})
        self.assertNotIn('WS1EC', json.dumps(self.saved))
        self.assertTrue([c for c in self.saved['connections'] if c['to'] == 'N1QFY'])

    def test_mobile_keeps_a_fixed_node_with_the_same_call(self):
        saved = {'WS1EC-7': {'type': 'BPQ', 'info': 'A fixed node on a hill in Maine', 'commands': ['BBS']}}
        nodes = {'WS1EC-15': bpq_node('WS1EC-15', heard='KS1R-15  {}\r\n'.format(self.FRESH)),
                 'KS1R-15': bpq_node('KS1R-15', '> 1 WS1EC-7 200 4\r\n', 'WS1EC-7  {}\r\n'.format(self.FRESH))}
        self.run_network(nodes, {('WS1EC-15', 'C 1 KS1R-15'): 'KS1R-15'}, saved, mobile=True, hops=1)
        self.assertEqual(self.saved['nodes']['WS1EC-7']['info'], 'A fixed node on a hill in Maine')
        ks1r = [n for k, n in self.saved['nodes'].items() if k.startswith('KS1R')][0]
        self.assertEqual(ks1r['neighbors'], ['WS1EC'])


class LinkTest(NodemapTest):
    """What is known about links, and the paths made from it."""

    FRESH, SAVED, LINKS = NetworkTest.FRESH, NetworkTest.SAVED, NetworkTest.LINKS
    run_network, nodes, dials = NetworkTest.run_network, NetworkTest.nodes, NetworkTest.dials

    def test_routes_with_frame_counts(self):
        # Laid out by DisplayRoute in BPQ's Cmd.c, also with a 2-digit port,
        # a full frame counter and a neighbor with no frames
        reply = ('CCEMA:WS1EC-15} Routes\n'
                 '> 1 WD1O-14   200   5!  47    3   6% 4 3000 23:10  0 200\n'
                 '>10 KC1UIX-3  192   6!!!12345    0   0% 4 3000 23:10  0 203 0.10s 0.12s 0\n'
                 '  8 W1BKW-15  192   5    0    3      4 3000 00:00  0 192\n')
        stats = self.crawler._parse_link_stats(reply)
        self.assertEqual(stats['WD1O'], [
            {'call': 'WD1O-14', 'port': 1, 'quality': 200, 'up': True, 'frames': 47, 'retries': 3}])
        self.assertEqual((stats['KC1UIX'][0]['port'], stats['KC1UIX'][0]['frames']), (10, 12345))
        self.assertEqual((stats['W1BKW'][0]['up'], stats['W1BKW'][0]['retries']), (False, 3))
        routes, ports, _, direct, _ = self.crawler._parse_routes(reply)
        self.assertEqual((routes['WD1O'], ports['KC1UIX'], direct), (200, 10, {'WD1O', 'KC1UIX'}))

    def test_plain_routes_have_no_frame_counts(self):
        stats = self.crawler._parse_link_stats('X:Y1ABC-1} Routes\n> 8 KB1TAE-15 192 3 \n> 1 KS1R-15 200 13!\n')
        self.assertEqual(stats['KS1R'], [{'call': 'KS1R-15', 'port': 1, 'quality': 200, 'up': True}])

    def test_what_was_measured_outweighs_the_quality_setting(self):
        now = nodemap._now()
        score = self.crawler._link_score
        good, bad = {'frames': 89, 'retries': 0}, {'frames': 26, 'retries': 55}     # KC1UIX-3's own
        self.assertGreater(score(203, 'A>B', 1, good, now), 230)
        self.assertLess(score(202, 'A>C', 1, bad, now), 130)
        self.assertEqual(score(200, 'A>D', 1, {}, now), 200)
        self.crawler.link_tests['A>D'] = [{'at': now, 'port': 1, 'ok': False}]
        self.assertLess(score(200, 'A>D', 1, {}, now), 130)
        self.assertEqual(score(200, 'A>D', 2, {}, now), 200)          # another port

    def test_fresh_result_outranks_what_the_map_says(self):
        nodes = self.path_map()
        now = nodemap._now()
        # The short way failed, and the long way was only heard but worked
        nodes['N1QFY-15']['link_stats'] = {'KB1TAE': [{'call': 'KB1TAE-15', 'port': 1, 'quality': 200, 'up': True}]}
        nodes['KB1TAE-15'].update(neighbors=['AB1KI'], heard_on_ports=[['AB1KI', 1]])
        path = lambda: self.crawler._find_path_to_node('AB1KI', nodes)
        self.assertEqual(path(), ['KS1R'])
        self.crawler.link_tests = {'KS1R>AB1KI': [{'at': now, 'port': 1, 'ok': False}],
                                   'KB1TAE>AB1KI': [{'at': now, 'port': 1, 'ok': True}]}
        self.assertEqual(path(), ['KB1TAE'])
        # A link the saved record does not list, only a test
        nodes['KB1TAE-15'].update(neighbors=[], heard_on_ports=[])
        self.assertEqual(path(), ['KB1TAE'])
        self.crawler.link_tests = {}
        nodes['KS1R-15']['last_crawled'] = '2026-08-24 23:39:36'
        old = self.crawler._link_options('KS1R-15', nodes['KS1R-15'])['AB1KI'][0]['score']
        self.assertTrue(60 < old < 200)

    def test_link_that_mostly_works_is_not_a_failed_link(self):
        # KS1R>AB1KI, 2026-12-31: worked 3 times, then failed once
        nodes, now = self.path_map(), nodemap._now()
        tests = [{'at': now, 'port': 1, 'ok': ok} for ok in (True, True, True, False)]
        self.crawler.link_tests['KS1R>AB1KI'] = tests
        report = self.quiet_paths(nodes, 'AB1KI')
        self.assertIn('worked 3 of 4 times, last ', report)
        self.assertNotIn('FAILED', report)
        score = lambda: self.crawler._link_options('KS1R-15', nodes['KS1R-15'])['AB1KI'][0]['score']
        mostly_good = score()
        tests[:] = [dict(t, ok=not t['ok']) for t in tests]
        self.assertTrue(score() < mostly_good / 2)

    def test_connect_by_another_way_says_nothing_about_the_link(self):
        # The node reaches W1BKW by its own route, though not on port 1
        saved = {'WS1EC-15': {'type': 'BPQ', 'commands': ['BBS'], 'direct_routes': {
            'W1BKW': {'quality': 192, 'port': 1}}, 'heard_on_ports': [['W1BKW', 1]]}, 'W1BKW-15': {}}
        nodes = {'WS1EC-15': bpq_node('WS1EC-15', heard='W1BKW-15  {}\r\n'.format(self.FRESH)),
                 'W1BKW-15': bpq_node('W1BKW-15')}
        crawler, _ = self.run_network(nodes, {('WS1EC-15', 'C W1BKW-15'): 'W1BKW-15'}, saved, target='W1BKW-15')
        self.assertIn('W1BKW', crawler.freshly_crawled)
        self.assertEqual([t['ok'] for t in self.saved['link_tests']['WS1EC>W1BKW']], [False])

    def test_port_closed_to_users_is_not_a_failed_link(self):
        links = dict(self.LINKS)
        links[('WS1EC-15', 'C 1 !KS1R-15')] = 'Sorry, port is for internode traffic only'
        links[('WS1EC-15', 'C KS1R-15')] = 'KS1R-15'
        heard = 'AB1KI-15  {0}\r\nN1QFY-15  {0}\r\n'.format(self.FRESH)
        crawler, _ = self.run_network(self.nodes(heard), links, self.SAVED, target='AB1KI-15')
        self.assertIn('AB1KI', crawler.freshly_crawled)
        self.assertNotIn('WS1EC>KS1R', crawler.link_tests)
        self.assertEqual([t['ok'] for t in crawler.link_tests['N1QFY>AB1KI']], [True])

    PORTS = [{'number': 1, 'port_type': 'rf', 'description': '145.01'}, {'number': 8, 'port_type': 'ip', 'description': 'AXIP'}]

    def path_map(self):
        def node(alias, **links):
            return {'type': 'BPQ', 'commands': ['BBS'], 'alias': alias, 'ports': self.PORTS, 'status': 'recent',
                    'last_crawled': nodemap._now(), 'neighbors': [], 'link_stats': {
                        base: [{'call': base + '-15', 'port': port, 'quality': quality, 'up': True}]
                        for base, (port, quality) in links.items()}}
        return {'WS1EC-15': node('CCEMA', KS1R=(1, 200), N1QFY=(1, 180), KB1TAE=(8, 240)),
                'KS1R-15': node('BURG', AB1KI=(1, 200)), 'N1QFY-15': node('Q', AB1KI=(1, 200)),
                'KB1TAE-15': node('TAE'), 'AB1KI-15': node('KNX', K1WJY=(1, 200)), 'K1WJY-10': node('')}

    def test_paths_give_a_backup_for_each_node_on_the_way(self):
        report = self.quiet_paths(self.path_map())
        self.assertIn('AB1KI-15  KNX\n  Main path\n'
                      '    WS1EC-15   C 1 !KS1R-15             radio     up, ', report)
        self.assertIn('  If KS1R-15 is down\n    WS1EC-15   C 1 !N1QFY-15 ', report)
        self.assertIn('  If AB1KI-15 is down\n    No other way known', report)
        self.assertIn('If AB1KI-15 is down, there is no known way to K1WJY-10', report)
        self.assertIn('  Without the internet\n    No other way known', report)          # KB1TAE
        self.assertNotIn('N1QFY-15', self.quiet_paths(self.path_map(), 'KB1TAE'))

    def quiet_paths(self, nodes, target=None):
        self.crawler.own_ssid = 'WS1EC-15'
        return self.crawler.paths_report(nodes, target)

    def test_paths_from_records_of_older_versions(self):
        nodes = self.path_map()
        ws1ec = nodes['WS1EC-15']
        del ws1ec['link_stats']
        # KS1R by an old ROUTES with no port, N1QFY down, AB1KI's old call heard
        ws1ec.update(direct_routes={'KS1R': {'quality': 200, 'port': None}}, routes={'KS1R': 200, 'N1QFY': 203},
                     neighbors=['KS1R', 'W1OLD'], heard_on_ports=[['KS1R', 1], ['W1OLD', 1]],
                     netrom_ssids={'KS1R': 'KS1R-2'})
        nodes['AB1KI-15']['gridsquare'] = 'FN54'
        nodes['W1OLD-15'] = {'alias': 'KNX', 'gridsquare': 'fn54', 'last_crawled': '2026-08-21 10:00:00'}
        links = self.crawler._link_table(nodes)['WS1EC-15']
        self.assertEqual({to: (o[0]['call'], o[0]['port'], o[0]['basis']) for to, o in links.items()}, {
            'KS1R-15': ('KS1R-15', 1, 'up'), 'N1QFY-15': ('N1QFY-15', None, 'listed'), 'AB1KI-15': ('AB1KI-15', 1, 'heard')})

    def test_result_counts_for_a_neighbor_listed_under_its_old_call(self):
        nodes = self.path_map()
        nodes['AB1KI-15']['gridsquare'] = 'FN54'
        nodes['W1OLD-15'] = {'alias': 'KNX', 'gridsquare': 'FN54', 'last_crawled': '2026-08-21 10:00:00'}
        stats = nodes['KS1R-15']['link_stats']
        stats['W1OLD'] = [dict(stats.pop('AB1KI')[0], call='W1OLD-15')]
        self.assertIn('C 1 !KS1R-15 ', self.quiet_paths(nodes, 'AB1KI').split('If ')[0])
        self.crawler.link_tests['KS1R>AB1KI'] = [{'at': nodemap._now(), 'port': 1, 'ok': False}]
        self.assertIn('C 1 !N1QFY-15 ', self.quiet_paths(nodes, 'AB1KI').split('If ')[0])

    def test_offline_node_is_not_a_way_through(self):
        nodes = self.path_map()
        nodes['KS1R-15']['status'] = 'offline'
        report = self.quiet_paths(nodes, 'AB1KI')
        self.assertNotIn('KS1R', report)
        self.assertIn('KS1R-15  BURG  (offline when last tried)', self.quiet_paths(nodes, 'KS1R'))

    def test_results_of_two_nodes_sharing_a_call_stay_apart(self):
        # K1LX-15 reached WD1O-15, which says nothing about WD1O-14
        nodes = self.path_map()
        nodes['KS1R-7'] = dict(nodes['KB1TAE-15'], alias='HF')
        self.crawler.loaded_nodes = nodes
        self.quiet(self.crawler._note_link, 'WS1EC', 'KS1R-7', '1', True)
        self.assertEqual(list(self.crawler.link_tests), ['WS1EC>KS1R-7'])
        self.assertNotIn('worked', self.quiet_paths(nodes, 'KS1R-15'))
        self.assertTrue(self.crawler._tested_lately('WS1EC-15', 'KS1R-7', 1))
        self.assertFalse(self.crawler._tested_lately('WS1EC-15', 'KS1R-15', 1))

    def test_paths_do_not_join_two_nodes_sharing_a_call(self):
        nodes = self.path_map()
        nodes['KS1R-7'] = dict(nodes['KB1TAE-15'], alias='HF')
        nodes['WS1EC-15'].update(netrom_ssids={'KS1R': 'KS1R-7'})
        nodes['WS1EC-15']['link_stats']['KS1R'][0]['call'] = 'KS1R-7'
        self.assertNotIn('KS1R', self.quiet_paths(nodes, 'AB1KI'))
        self.assertEqual(self.crawler._find_path_to_node('AB1KI', nodes), ['N1QFY'])

    def link_test_run(self, limit=None, links=None, change=None):
        nodes = self.path_map()
        if change:
            change(nodes)
        links = dict(links or {})
        links.setdefault(('WS1EC-15', 'C 1 KS1R-15'), 'KS1R-15')
        links.setdefault(('KS1R-15', 'C 1 AB1KI-15'), 'AB1KI-15')
        network = FakeNetwork(
            {call: bpq_node(call, heard='W1ZE-1  {}\r\n'.format(self.FRESH)) for call in nodes},
            links)
        with open('nodemap.json', 'w') as f:
            json.dump({'nodes': nodes, 'connections': [], 'note': 'kept'}, f)
        crawler = self.new_crawler()
        crawler.own_ssid, crawler.username, crawler.password = 'WS1EC-15', 'TEST', 'test'
        old, nodemap.telnetlib = nodemap.telnetlib, network
        try:
            result = self.quiet(crawler.test_links, limit)
        finally:
            nodemap.telnetlib = old
        with open('nodemap.json') as f:
            data = json.load(f)
        for node in list(data['nodes'].values()) + list(nodes.values()):
            for field in ('last_seen', 'days_since_seen', 'status'):
                node.pop(field, None)
        self.assertEqual((data['nodes'], data['note']), (nodes, 'kept'))     # all else is left alone
        return result, network, {k: [t['ok'] for t in v] for k, v in data['link_tests'].items()}

    def test_every_radio_link_is_tested_once(self):
        result, network, tests = self.link_test_run()
        self.assertEqual({link for link, results in tests.items() if results[-1]}, {'WS1EC>KS1R', 'KS1R>AB1KI'})
        self.assertEqual({link for link, results in tests.items() if not results[-1]}, {'WS1EC>N1QFY', 'AB1KI>K1WJY'})
        self.assertEqual(self.dials(network)[:2], [
            ('WS1EC-15', 'C 1 !KS1R-15 S'), ('WS1EC-15', 'C 1 !N1QFY-15 S')])
        self.assertNotIn('KB1TAE', json.dumps(network.log))         # internet, not asked for
        self.assertEqual(network.logins, 1)

    def test_connection_lost_during_a_test(self):
        # W1EMA-15, 2026-12-31: the link dropped, and the next write crashed
        def drop(_session):
            raise ConnectionResetError(104, 'Connection reset by peer')
        result, network, tests = self.link_test_run(links={('KS1R-15', 'C 1 AB1KI-15'): drop})
        self.assertNotIn('KS1R>AB1KI', tests)               # says nothing about the link
        self.assertEqual(set(tests['WS1EC>KS1R']), {True})
        self.assertIn('N1QFY', json.dumps(network.log))

    def test_silence_is_not_a_failed_link(self):
        _, _, tests = self.link_test_run(links={('AB1KI-15', 'C 1 K1WJY-15'): None})
        self.assertNotIn('AB1KI>K1WJY', tests)

    def test_node_we_came_through_is_not_called(self):
        # Which ones got no answer on 2026-12-31, and which one worked
        reuses = self.crawler._reuses_our_link
        self.assertTrue(reuses(['WD1O', 'KS1R-15'], 'WD1O-14'))
        self.assertTrue(reuses(['WD1O', 'N1QFY-15'], 'WD1O-14'))
        self.assertTrue(reuses(['WD1O', 'K1LX', 'KX1EMA-15'], 'K1LX-15'))
        self.assertTrue(reuses(['WD1O', 'K1LX', 'N1REX-15'], 'K1LX-15'))
        self.assertFalse(reuses(['WD1O', 'K1LX', 'N1REX-15'], 'WD1O-14'))
        self.assertFalse(reuses(['WD1O'], 'WS1EC-15'))

        def back(nodes):
            nodes['AB1KI-15']['link_stats']['KS1R'] = [{'call': 'KS1R-15', 'port': 1, 'quality': 200, 'up': True}]
        _, network, tests = self.link_test_run(change=back)
        self.assertNotIn('AB1KI>KS1R', tests)
        self.assertNotIn('KS1R-15 S', json.dumps([c for at, c in network.log if at == 'AB1KI-15']))

    def test_node_that_answered_a_test_is_not_down(self):
        nodes = self.path_map()
        nodes['KS1R-15']['status'] = 'offline'
        self.crawler.previous_crawl_time = '2026-12-31 00:09:20'
        self.crawler.link_tests['WS1EC>KS1R'] = [{'at': '2026-12-31 00:47:46', 'port': 1, 'ok': True}]
        self.assertNotIn('offline', self.quiet_paths(nodes, 'KS1R'))
        self.crawler.previous_crawl_time = '2026-12-31 09:00:00'
        self.assertIn('offline', self.quiet_paths(nodes, 'KS1R'))

    def test_internet_link_is_not_held_to_its_port(self):
        saved = self.path_map()
        saved['KB1TAE-15'].update(info='x')
        nodes = {'WS1EC-15': bpq_node('WS1EC-15'), 'KB1TAE-15': bpq_node('KB1TAE-15')}
        crawler, network = self.run_network(
            nodes, {('WS1EC-15', 'C 8 KB1TAE-15'): 'KB1TAE-15'}, saved, target='KB1TAE-15')
        self.assertEqual(self.dials(network), [('WS1EC-15', 'C 8 KB1TAE-15')])
        self.assertIn('C 8 KB1TAE-15 ', self.quiet_paths(self.path_map(), 'KB1TAE'))

    def test_link_tests_can_be_limited(self):
        result, network, tests = self.link_test_run(limit=1)
        self.assertEqual((sum(result), len(tests)), (1, 1))

    def test_results_from_two_stations_are_combined(self):
        mine = {'at': '2026-12-30 10:00:00', 'port': 1, 'ok': True}
        theirs = {'at': '2026-12-31 13:00:00', 'port': 1, 'ok': False}
        ours = node_map('WS1EC', {}, link_tests={'A>B': [mine]})
        other = node_map('AB1KI', {}, offset=0, link_tests={'A>B': [theirs], 'C>D': [theirs]})
        ours['nodes'], other['nodes'] = {'KS1R-15': {}}, {'KS1R-15': {}}
        merged = MergeTest.merge(self, ours, other)['link_tests']
        self.assertEqual(merged['A>B'], [mine, dict(theirs, at='2026-12-31 08:00:00')])
        self.assertEqual(len(merged['C>D']), 1)


if __name__ == '__main__':
    unittest.main()
