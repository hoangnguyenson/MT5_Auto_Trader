import pg from 'pg';
import { uuidv7 } from '../db/schema/utils.ts';

export interface OutboxEmailMessage {
  notificationId: string;
  userId: string;
  recipient: string;
  templateCode: string;
  idempotencyKey: string;
  // Kept only in non-production memory sink for automated test verification; NEVER stored in PostgreSQL!
  ephemeralTestVariables?: Record<string, string>;
  createdAt: string;
}

const capturedTestOutbox: OutboxEmailMessage[] = [];

export async function enqueueNotification(
  client: pg.PoolClient,
  params: {
    userId: string;
    channel: 'EMAIL' | 'TELEGRAM';
    templateCode: string;
    idempotencyKey: string;
    recipient: string;
    safePayload?: Record<string, unknown>;
    ephemeralTestVariables?: Record<string, string>;
  },
): Promise<string> {
  const id = uuidv7();
  const res = await client.query<{ id: string }>(
    `INSERT INTO public.notifications (
       id, user_id, channel, template_code, idempotency_key, recipient, payload, status
     )
     VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, 'PENDING')
     ON CONFLICT (idempotency_key) DO UPDATE
       SET recipient = EXCLUDED.recipient
     RETURNING id`,
    [
      id,
      params.userId,
      params.channel,
      params.templateCode,
      params.idempotencyKey,
      params.recipient,
      JSON.stringify(params.safePayload ?? {}),
    ],
  );

  const persistedId = res.rows[0]!.id;

  if (process.env.NODE_ENV !== 'production') {
    capturedTestOutbox.push({
      notificationId: persistedId,
      userId: params.userId,
      recipient: params.recipient,
      templateCode: params.templateCode,
      idempotencyKey: params.idempotencyKey,
      ephemeralTestVariables: params.ephemeralTestVariables,
      createdAt: new Date().toISOString(),
    });
    if (capturedTestOutbox.length > 500) {
      capturedTestOutbox.shift();
    }
  }

  return persistedId;
}

export function getCapturedOutboxForTest(recipient?: string, templateCode?: string): OutboxEmailMessage[] {
  if (process.env.NODE_ENV === 'production') {
    return [];
  }
  return capturedTestOutbox.filter(
    (m) =>
      (!recipient || m.recipient.toLowerCase() === recipient.toLowerCase()) &&
      (!templateCode || m.templateCode === templateCode),
  );
}

export function clearCapturedOutboxForTest(): void {
  capturedTestOutbox.length = 0;
}
