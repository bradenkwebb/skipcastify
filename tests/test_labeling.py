import json

import pytest

from skipcastify.services import labeling
from skipcastify.services.ground_truth import GroundTruthStore
from tests.test_server import client  # noqa: F401  (fixture)

AUTH = {'Authorization': 'Basic dGVzdHVzZXI6dGVzdHBhc3M='}  # testuser:testpass
EP = 'mypodcast-ep_1'
SEGS = [{'start': 0, 'end': 4000, 'text': 'This episode is brought to you by Acme.'},
        {'start': 4000, 'end': 9000, 'text': 'Use code SKIP.'},
        {'start': 9000, 'end': 15000, 'text': 'Welcome back to the show.'}]


@pytest.fixture
def data(client):  # noqa: F811
    c, tmp = client
    (tmp / 'transcripts').mkdir()
    (tmp / 'transcripts' / f'{EP}_transcript.json').write_text(json.dumps(SEGS))
    (tmp / 'podcasts' / 'raw' / 'mypodcast' / f'{EP}.mp3').write_bytes(b'ID3' + b'\0' * 2000)
    (tmp / 'metrics').mkdir()
    (tmp / 'metrics' / 'events.jsonl').write_text(json.dumps({
        'event': 'episode_complete', 'ts': '2026-11-01T10:00:00', 'feed_slug': 'mypodcast',
        'episode_name': EP, 'spans': [{'start_ms': 4100, 'end_ms': 8000, 'label': 'ADVERTISEMENT'}]}) + '\n')
    return c, tmp


def put(c, spans, reviewed=False, headers=None):
    h = {**AUTH, 'X-Skipcastify': '1'} if headers is None else headers
    return c.put(f'/api/label/{EP}.json', json={'spans': spans, 'reviewed': reviewed}, headers=h)


def test_routes_require_auth(data):
    c, _ = data
    for url in ('/label', f'/label/{EP}', '/api/label/episodes.json', f'/api/label/{EP}.json', f'/api/label/{EP}/audio',
                f'/api/label/{EP}/words.json'):
        assert c.get(url).status_code == 401, url


def test_unknown_or_traversal_episode_404(data):
    c, _ = data
    for name in ('nope', '..%2F..%2Fetc', '.hidden'):
        assert c.get(f'/api/label/{name}.json', headers=AUTH).status_code == 404


def test_episode_list_and_load(data):
    c, _ = data
    eps = c.get('/api/label/episodes.json', headers=AUTH).get_json()
    assert [(e['name'], e['feed'], e['has_predictions'], e['labeled_spans']) for e in eps] == \
        [(EP, 'mypodcast', True, None)]
    d = c.get(f'/api/label/{EP}.json', headers=AUTH).get_json()
    assert d['segments'] == SEGS and d['has_audio'] and d['spans'] == [] and d['feed'] == 'mypodcast'
    assert d['predictions'] == [{'start_ms': 4100, 'end_ms': 8000, 'label': 'ADVERTISEMENT'}]


def test_save_round_trip_and_ground_truth_compat(data):
    c, tmp = data
    spans = [{'start_ms': 4000, 'end_ms': 9000, 'label': 'ad'},
             {'start_ms': 0, 'end_ms': 4000, 'label': 'self_promo'}]
    r = put(c, spans, reviewed=True)
    assert r.status_code == 200
    doc = json.loads(labeling.label_path(tmp, EP).read_text())
    assert doc['reviewed'] and doc['version'] == 2
    assert [s['label'] for s in doc['spans']] == ['self_promo', 'ad']  # sorted
    assert c.get('/api/label/episodes.json', headers=AUTH).get_json()[0]['reviewed']
    # The evaluator sees ads and self-promo (both should be cut), not intro/outro.
    labeling.save_labels(tmp, EP, spans + [{'start_ms': 9000, 'end_ms': 15000, 'label': 'intro_outro'}], True)
    gt = GroundTruthStore(str(tmp / 'labels' / 'ground_truth')).load_labels(EP)
    assert sorted((g.start_ms, g.end_ms) for g in gt) == [(0, 4000), (4000, 9000)]


def test_empty_reviewed_save_records_no_ads(data):
    c, tmp = data
    assert put(c, [], reviewed=True).status_code == 200
    assert json.loads(labeling.label_path(tmp, EP).read_text())['spans'] == []


@pytest.mark.parametrize('bad', [
    [{'start_ms': 5, 'end_ms': 1, 'label': 'ad'}],
    [{'start_ms': 0, 'end_ms': 1, 'label': 'ADVERTISEMENT'}],
    [{'start_ms': 0, 'end_ms': 1, 'label': 'uncertain'}],
    [{'start_ms': 0, 'label': 'ad'}],
    'nope',
])
def test_save_rejects_bad_spans(data, bad):
    c, tmp = data
    assert put(c, bad).status_code == 400
    assert not labeling.label_path(tmp, EP).exists()


def test_save_needs_csrf_header(data):
    c, tmp = data
    assert put(c, [], headers=AUTH).status_code == 403
    form = c.put(f'/api/label/{EP}.json', data='spans=', headers={**AUTH, 'X-Skipcastify': '1'})
    assert form.status_code == 403
    assert not labeling.label_path(tmp, EP).exists()


def test_audio_serves_raw_file_with_ranges(data):
    c, _ = data
    r = c.get(f'/api/label/{EP}/audio', headers={**AUTH, 'Range': 'bytes=0-9'})
    assert r.status_code == 206 and r.data == b'ID3' + b'\0' * 7 and r.mimetype == 'audio/mpeg'


def test_feed_inferred_without_events(data):
    c, tmp = data
    (tmp / 'metrics' / 'events.jsonl').unlink()
    d = c.get(f'/api/label/{EP}.json', headers=AUTH).get_json()
    assert d['has_audio'] and d['predictions'] == []


def test_list_uses_feed_release_dates_and_durations(data):
    c, tmp = data
    (tmp / 'transcripts' / 'mypodcast-ep_2_transcript.json').write_text(json.dumps(SEGS))
    (tmp / 'feeds' / 'mypodcast.xml').write_text(
        '<rss><channel><title>t</title>'
        '<item><title>Ep 1</title><pubDate>Mon, 02 Nov 2026 09:00:00 +0000</pubDate></item>'
        '<item><title>Ep 2</title><pubDate>Mon, 05 Jan 2026 09:00:00 GMT</pubDate></item>'
        '</channel></rss>')
    with open(tmp / 'metrics' / 'events.jsonl', 'a') as f:
        f.write(json.dumps({'event': 'episode_start', 'episode_name': EP, 'raw_duration_s': 3094.7}) + '\n')
    eps = c.get('/api/label/episodes.json', headers=AUTH).get_json()
    assert [(e['name'], e['released'][:10], e['duration_s']) for e in eps] == \
        [(EP, '2026-11-02', 3094.7), ('mypodcast-ep_2', '2026-01-05', None)]


def test_unknown_release_date_falls_back_to_transcribed(data):
    c, _ = data
    e = c.get('/api/label/episodes.json', headers=AUTH).get_json()[0]
    assert e['released'] is None and e['date'] == e['transcribed']


def test_word_timings_are_served_when_saved(data):
    c, tmp = data
    assert c.get(f'/api/label/{EP}.json', headers=AUTH).get_json()['has_words'] is False
    assert c.get(f'/api/label/{EP}/words.json', headers=AUTH).status_code == 404
    (tmp / 'transcripts' / f'{EP}_words.json').write_text(json.dumps(
        [[[0, 300, 'This'], [350, 800, 'episode']], [[4000, 4400, 'Use']], []]))
    assert c.get(f'/api/label/{EP}.json', headers=AUTH).get_json()['has_words'] is True
    assert c.get(f'/api/label/{EP}/words.json', headers=AUTH).get_json() == {
        'start': [0, 350, 4000], 'end': [300, 800, 4400], 'word': ['This', 'episode', 'Use']}


AD = [{'start_ms': 0, 'end_ms': 9000, 'label': 'ad'}]


def saved(tmp):
    return json.loads(labeling.label_path(tmp, EP).read_text())


def put_from(c, started_from, spans=AD):
    return c.put(f'/api/label/{EP}.json', headers={**AUTH, 'X-Skipcastify': '1'},
                 json={'spans': spans, 'reviewed': False, 'started_from': started_from})


def write_draft(tmp, run='claude-2026-12-22', created='2026-12-22T00:00:00+00:00', **extra):
    path = tmp / 'labels' / 'drafts' / run / f'{EP}_labels.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'created': created, 'spans': [{**AD[0], 'edges': ['file', 'join']}], **extra}))


def load(c):
    return c.get(f'/api/label/{EP}.json', headers=AUTH).get_json()


def test_unlabeled_episode_starts_empty_with_no_draft(data):
    c, _ = data
    d = load(c)
    assert d['started_from'] is None and d['draft'] is None


def test_newest_draft_is_offered_and_recorded(data):
    c, tmp = data
    write_draft(tmp)
    write_draft(tmp, run='another-run', created='2026-12-23T00:00:00+00:00')
    assert load(c)['draft'] == {'run': 'another-run', 'spans': AD}
    assert put_from(c, 'another-run').status_code == 200
    assert saved(tmp)['started_from'] == load(c)['started_from'] == 'another-run'


def test_client_that_omits_started_from_keeps_it(data):
    """The iOS app sends only spans and reviewed."""
    c, tmp = data
    write_draft(tmp)
    put_from(c, 'claude-2026-12-22')
    assert put(c, [], reviewed=True).status_code == 200
    assert saved(tmp)['started_from'] == 'claude-2026-12-22'


def test_old_label_file_stays_unknown(data):
    c, tmp = data
    put(c, AD)
    assert 'started_from' not in saved(tmp) and load(c)['started_from'] == 'unknown'


def test_undoing_a_draft_load_restores_unknown(data):
    c, tmp = data
    write_draft(tmp)
    put(c, AD)
    put_from(c, 'claude-2026-12-22')
    assert put_from(c, 'unknown').status_code == 200
    assert saved(tmp)['started_from'] == 'unknown'


def test_pipeline_start_names_the_run(data):
    c, tmp = data
    assert put_from(c, 'pipeline:2026-11-01T10:00:00').status_code == 200
    assert saved(tmp)['started_from'] == 'pipeline:2026-11-01T10:00:00'


@pytest.mark.parametrize('bad', ['nope', '../ground_truth', 'pipeline:', 'pipeline:1999-01-01', 5, ['x'], {}])
def test_unknown_origin_is_rejected(data, bad):
    c, tmp = data
    assert put_from(c, bad).status_code == 400
    assert not labeling.label_path(tmp, EP).exists()


def test_stored_origin_outlives_its_draft(data):
    c, tmp = data
    write_draft(tmp)
    put_from(c, 'claude-2026-12-22')
    (tmp / 'labels' / 'drafts' / 'claude-2026-12-22' / f'{EP}_labels.json').unlink()
    assert put_from(c, 'claude-2026-12-22').status_code == 200


def test_audio_hash_is_copied_once(data):
    c, tmp = data
    sidecar = tmp / 'transcripts' / f'{EP}_transcript.sha256'
    sidecar.write_text('aaa')
    put(c, AD)
    sidecar.write_text('bbb')
    put(c, [])
    assert saved(tmp)['audio_sha256'] == 'aaa'


def test_draft_of_other_audio_or_broken_is_not_offered(data):
    c, tmp = data
    (tmp / 'transcripts' / f'{EP}_transcript.sha256').write_text('aaa')
    write_draft(tmp, audio_sha256='bbb')
    write_draft(tmp, run='broken', audio_sha256='aaa', spans='nope')
    assert load(c)['draft'] is None
    write_draft(tmp, audio_sha256='aaa')
    assert load(c)['draft']['run'] == 'claude-2026-12-22'


def test_training_labels_prefer_reviewed_then_the_newest_matching_draft(data):
    c, tmp = data
    (tmp / 'transcripts' / f'{EP}_transcript.sha256').write_text('aaa')
    assert labeling.training_labels(tmp, EP) is None  # the pipeline's own cuts are never used
    write_draft(tmp, audio_sha256='aaa')
    write_draft(tmp, run='other-audio', created='2026-12-24T00:00:00+00:00', audio_sha256='bbb')
    draft = {'source': 'claude-2026-12-22', 'spans': AD, 'audio_sha256': 'aaa'}
    assert labeling.training_labels(tmp, EP) == draft
    put(c, [], reviewed=False)
    assert labeling.training_labels(tmp, EP) == draft
    put(c, [], reviewed=True)
    assert labeling.training_labels(tmp, EP) == {'source': 'reviewed', 'spans': [], 'audio_sha256': 'aaa'}


ANSWER = {'label': 'ad', 'start': 0.0, 'end': 9.0004, 'start_how': 'file', 'end_how': 'join', 'what': 'Acme', 'note': ''}


def test_an_agents_answer_becomes_a_draft_not_a_review(data):
    c, tmp = data
    path = labeling.save_draft(tmp, EP, 'claude-abc123', [ANSWER], 'aaa', actor='claude')
    doc = json.loads(path.read_text())
    assert (doc['actor'], doc['audio_sha256'], 'reviewed' in doc) == ('claude', 'aaa', False)
    assert doc['spans'] == [{**AD[0], 'edges': ['file', 'join'], 'what': 'Acme', 'note': ''}]
    assert load(c)['draft'] == {'run': 'claude-abc123', 'spans': AD}
    assert load(c)['reviewed'] is False


@pytest.mark.parametrize('run, span', [('../ground_truth', ANSWER), ('ok', {**ANSWER, 'end': 0}),
                                       ('ok', {**ANSWER, 'label': 'music'})])
def test_a_bad_answer_is_not_saved(data, run, span):
    _, tmp = data
    with pytest.raises(ValueError):
        labeling.save_draft(tmp, EP, run, [span], 'aaa')
    assert not (tmp / 'labels').exists()


def blanks(tmp):
    return [(s['start'], s['end']) for s in labeling.load_episode(tmp, EP)['segments'] if s.get('blank')]


def test_long_stretches_without_a_transcript_get_a_line(data):
    _, tmp = data
    segs = [{'start': 6000, 'end': 9000, 'text': 'a'}, {'start': 13000, 'end': 14000, 'text': 'b'},
            {'start': 46000, 'end': 47000, 'text': 'c'}]
    (tmp / 'transcripts' / f'{EP}_transcript.json').write_text(json.dumps(segs))
    assert blanks(tmp) == [(0, 6000), (14000, 46000)]
    with open(tmp / 'metrics' / 'events.jsonl', 'a') as f:
        f.write(json.dumps({'event': 'episode_start', 'episode_name': EP, 'raw_duration_s': 60.0}) + '\n')
    assert blanks(tmp) == [(0, 6000), (14000, 46000), (47000, 60000)]


def test_label_past_the_last_line_gets_a_line_without_a_known_duration(data):
    _, tmp = data
    labeling.save_labels(tmp, EP, [{'start_ms': 16000, 'end_ms': 48000, 'label': 'ad'}], False)
    assert blanks(tmp) == [(15000, 48000)]
