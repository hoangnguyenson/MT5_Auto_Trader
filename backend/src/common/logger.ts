const SENSITIVE_KEY_PATTERN =
  /(password|passwd|pwd|secret|private_key|privatekey|totp|token|api_key|apikey|card_number|cvv|cvc|authorization|cookie|signature)/i;

export function redactForLog(value: unknown, depth = 0): unknown {
  if (depth > 6 || value === null || value === undefined) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactForLog(item, depth + 1));
  }
  if (typeof value === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (SENSITIVE_KEY_PATTERN.test(k)) {
        out[k] = '[REDACTED]';
      } else {
        out[k] = redactForLog(v, depth + 1);
      }
    }
    return out;
  }
  return value;
}

function emit(level: 'INFO' | 'WARN' | 'ERROR', message: string, meta?: Record<string, unknown>) {
  if (process.env.NODE_ENV === 'test' && level === 'INFO') {
    return;
  }
  const payload = {
    ts: new Date().toISOString(),
    level,
    msg: message,
    ...(meta ? (redactForLog(meta) as Record<string, unknown>) : {}),
  };
  const line = JSON.stringify(payload);
  if (level === 'ERROR') {
    console.error(line);
  } else {
    console.log(line);
  }
}

export const logger = {
  info(message: string, meta?: Record<string, unknown>) {
    emit('INFO', message, meta);
  },
  warn(message: string, meta?: Record<string, unknown>) {
    emit('WARN', message, meta);
  },
  error(message: string, meta?: Record<string, unknown>) {
    emit('ERROR', message, meta);
  },
};
