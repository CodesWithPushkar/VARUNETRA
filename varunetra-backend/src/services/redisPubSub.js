const net = require('node:net');

const CHANNEL_EVENTS = 'varunetra:events';
const REFRESH_EVENT_TYPES = new Set(['slicks.detected', 'slicks.aged', 'slick.attributed']);

function encodeCommand(args) {
  let out = `*${args.length}\r\n`;
  for (const arg of args) {
    const str = String(arg);
    out += `$${Buffer.byteLength(str, 'utf8')}\r\n${str}\r\n`;
  }
  return out;
}

/**
 * Minimal streaming RESP2 parser for Redis SUBSCRIBE messages.
 * Handles chunked TCP reads without external npm dependencies.
 */
function createRespParser(onValue) {
  let buffer = Buffer.alloc(0);

  function tryParse(offset) {
    if (offset >= buffer.length) return null;
    const prefix = String.fromCharCode(buffer[offset]);
    const lineEnd = buffer.indexOf('\r\n', offset);
    if (lineEnd === -1) return null;
    const header = buffer.slice(offset + 1, lineEnd).toString('utf8');

    if (prefix === '+' || prefix === '-') {
      return { value: header, next: lineEnd + 2 };
    }
    if (prefix === ':') {
      return { value: Number(header), next: lineEnd + 2 };
    }
    if (prefix === '$') {
      const len = Number(header);
      if (len === -1) return { value: null, next: lineEnd + 2 };
      const dataStart = lineEnd + 2;
      const dataEnd = dataStart + len;
      if (buffer.length < dataEnd + 2) return null;
      return { value: buffer.slice(dataStart, dataEnd).toString('utf8'), next: dataEnd + 2 };
    }
    if (prefix === '*') {
      const count = Number(header);
      if (count === -1) return { value: null, next: lineEnd + 2 };
      const items = [];
      let cursor = lineEnd + 2;
      for (let i = 0; i < count; i++) {
        const parsed = tryParse(cursor);
        if (!parsed) return null;
        items.push(parsed.value);
        cursor = parsed.next;
      }
      return { value: items, next: cursor };
    }
    return null;
  }

  return chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    while (buffer.length > 0) {
      const parsed = tryParse(0);
      if (!parsed) break;
      buffer = buffer.slice(parsed.next);
      onValue(parsed.value);
    }
  };
}

function parseRedisUrl(redisUrl) {
  const url = new URL(redisUrl);
  return {
    host: url.hostname || '127.0.0.1',
    port: Number(url.port || 6379),
    password: url.password ? decodeURIComponent(url.password) : null,
  };
}

function handlePubSubPayload(rawJson, onRefresh, onEvent) {
  let event;
  try {
    event = JSON.parse(rawJson);
  } catch {
    return false;
  }
  if (!event || typeof event.event_type !== 'string') return false;
  if (typeof onEvent === 'function') onEvent(event);
  if (REFRESH_EVENT_TYPES.has(event.event_type) && typeof onRefresh === 'function') {
    onRefresh(event);
    return true;
  }
  return false;
}

function startRedisPubSub({
  redisUrl = process.env.REDIS_URL,
  channel = CHANNEL_EVENTS,
  onRefresh,
  onEvent,
  reconnectMs = 5_000,
} = {}) {
  if (!redisUrl) {
    console.info('[PubSub] REDIS_URL not set; event-driven cache refresh disabled');
    return { stop: () => {} };
  }

  let stopped = false;
  let socket = null;
  let timer = null;

  function connect() {
    if (stopped) return;
    const { host, port, password } = parseRedisUrl(redisUrl);
    socket = net.createConnection({ host, port });

    const feed = createRespParser(msg => {
      if (Array.isArray(msg) && msg[0] === 'message' && msg[1] === channel) {
        handlePubSubPayload(String(msg[2]), onRefresh, onEvent);
      }
    });

    socket.on('connect', () => {
      console.info(`[PubSub] Subscribed to ${channel} on ${host}:${port}`);
      if (password) socket.write(encodeCommand(['AUTH', password]));
      socket.write(encodeCommand(['SUBSCRIBE', channel]));
    });

    socket.on('data', feed);

    socket.on('error', err => {
      console.warn(`[PubSub] Redis error (${err.message}); cache stays on 24h fallback`);
    });

    socket.on('close', () => {
      socket = null;
      if (!stopped) {
        timer = setTimeout(connect, reconnectMs);
        timer.unref();
      }
    });
  }

  connect();

  return {
    stop: () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      if (socket) socket.destroy();
    },
  };
}

module.exports = {
  CHANNEL_EVENTS,
  REFRESH_EVENT_TYPES,
  createRespParser,
  encodeCommand,
  handlePubSubPayload,
  startRedisPubSub,
};
