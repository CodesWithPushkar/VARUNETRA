const assert = require('node:assert/strict');
const { test } = require('node:test');
const {
  createRespParser,
  encodeCommand,
  handlePubSubPayload,
} = require('../src/services/redisPubSub');

test('encodes RESP2 commands properly', () => {
  assert.equal(
    encodeCommand(['SUBSCRIBE', 'varunetra:events']),
    '*2\r\n$9\r\nSUBSCRIBE\r\n$16\r\nvarunetra:events\r\n'
  );
});

test('parses chunked RESP2 Pub/Sub array messages', () => {
  const received = [];
  const feed = createRespParser(msg => received.push(msg));

  const frame =
    '*3\r\n$7\r\nmessage\r\n$16\r\nvarunetra:events\r\n$32\r\n{"event_type":"slicks.detected"}\r\n';
  // Split across two TCP chunks mid-frame
  feed(Buffer.from(frame.slice(0, 24), 'utf8'));
  assert.equal(received.length, 0);
  feed(Buffer.from(frame.slice(24), 'utf8'));

  assert.equal(received.length, 1);
  assert.deepEqual(received[0], [
    'message',
    'varunetra:events',
    '{"event_type":"slicks.detected"}',
  ]);
});

test('triggers cache refresh only on valid slick lifecycle events', () => {
  const refreshed = [];
  const streamed = [];

  assert.equal(
    handlePubSubPayload(
      JSON.stringify({ event_type: 'slicks.detected', payload: { slick_count: 5 } }),
      ev => refreshed.push(ev.event_type),
      ev => streamed.push(ev.event_type)
    ),
    true
  );

  assert.equal(
    handlePubSubPayload(
      JSON.stringify({ event_type: 'slick.attributed', payload: { spill_id: 's1' } }),
      ev => refreshed.push(ev.event_type),
      ev => streamed.push(ev.event_type)
    ),
    true
  );

  assert.equal(
    handlePubSubPayload(
      JSON.stringify({ event_type: 'pipeline.failed', payload: { error: 'boom' } }),
      ev => refreshed.push(ev.event_type),
      ev => streamed.push(ev.event_type)
    ),
    false
  );

  assert.equal(handlePubSubPayload('not-json', () => {}, () => {}), false);
  assert.deepEqual(refreshed, ['slicks.detected', 'slick.attributed']);
  assert.deepEqual(streamed, ['slicks.detected', 'slick.attributed', 'pipeline.failed']);
});
