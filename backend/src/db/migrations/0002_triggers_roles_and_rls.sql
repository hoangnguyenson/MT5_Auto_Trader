-- ============================================================================
-- MIGRATION 0002: ROLES, SECURITY DEFINER FUNCTIONS, TRIGGERS & FORCE RLS
-- Engine: PostgreSQL 16+
-- Task: TASK 03 — Database Schema & Migrations (CRIT-01, HIGH-01..05, INFO-R2-01)
-- ============================================================================

DO $$
DECLARE
  r_name TEXT;
BEGIN
  FOREACH r_name IN ARRAY ARRAY['app_rw', 'app_login', 'app_audit_definer', 'app_lookup_definer']
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r_name) THEN
      RAISE EXCEPTION 'Required PostgreSQL role % is missing. Run cluster role bootstrap first.', r_name;
    END IF;
  END LOOP;
END
$$;

-- ----------------------------------------------------------------------------
-- 1. STRICT PRIVILEGE HARDENING (ADR-007, HIGH-04, INFO-R2-01)
-- ----------------------------------------------------------------------------
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, app_login;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, app_login;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC, app_login;

ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO app_rw, app_audit_definer, app_lookup_definer;

-- Grant baseline DML to app_rw (governed by ENABLE + FORCE ROW LEVEL SECURITY),
-- then revoke mutating DML on append-only audit/ledger tables.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
REVOKE UPDATE, DELETE ON
  public.audit_logs,
  public.admin_actions,
  public.subscription_events,
  public.license_events,
  public.device_events,
  public.execution_job_events,
  public.affiliate_credit_events
FROM app_rw;
REVOKE DELETE ON public.payment_webhook_events FROM app_rw;

-- Minimal explicit grants for NOLOGIN BYPASSRLS definer roles (INFO-R2-01)
GRANT SELECT ON public.audit_logs TO app_audit_definer;

GRANT SELECT ON
  public.users,
  public.user_profiles,
  public.auth_verification_tokens,
  public.user_sessions,
  public.device_sessions,
  public.orders,
  public.subscriptions,
  public.devices
TO app_lookup_definer;
GRANT SELECT, INSERT, UPDATE ON public.desktop_auth_handoffs TO app_lookup_definer;

-- ----------------------------------------------------------------------------
-- 2. SAFE RLS SESSION CONTEXT HELPERS
-- ----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.app_current_user_id()
RETURNS UUID
LANGUAGE sql
STABLE
AS $$
  SELECT NULLIF(pg_catalog.current_setting('app.current_user_id', true), '')::UUID;
$$;

CREATE OR REPLACE FUNCTION public.app_is_privileged_context()
RETURNS BOOLEAN
LANGUAGE sql
STABLE
AS $$
  SELECT COALESCE(pg_catalog.current_setting('app.current_role', true), '')
         IN ('ADMIN', 'SUPER_ADMIN', 'SYSTEM');
$$;

-- Deterministic delimiter-collision-free JSON-array audit entry hash formula shared by trigger & verifiers
CREATE OR REPLACE FUNCTION public.fn_compute_audit_entry_hash(
  p_seq_no BIGINT,
  p_id UUID,
  p_actor_user_id UUID,
  p_actor_role VARCHAR,
  p_tenant_user_id UUID,
  p_action VARCHAR,
  p_target_type VARCHAR,
  p_target_id VARCHAR,
  p_reason TEXT,
  p_before_state JSONB,
  p_after_state JSONB,
  p_metadata JSONB,
  p_ip_address VARCHAR,
  p_user_agent VARCHAR,
  p_request_id VARCHAR,
  p_created_at TIMESTAMPTZ,
  p_prev_hash CHAR(64)
)
RETURNS CHAR(64)
LANGUAGE sql
IMMUTABLE
AS $$
  SELECT encode(
    public.digest(
      convert_to(
        jsonb_build_array(
          p_seq_no::TEXT,
          p_id::TEXT,
          p_actor_user_id::TEXT,
          p_actor_role,
          p_tenant_user_id::TEXT,
          p_action,
          p_target_type,
          p_target_id,
          p_reason,
          p_before_state,
          p_after_state,
          COALESCE(p_metadata, '{}'::jsonb),
          p_ip_address,
          p_user_agent,
          p_request_id,
          to_char(p_created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
          btrim(p_prev_hash)
        )::TEXT,
        'UTF8'
      ),
      'sha256'
    ),
    'hex'
  )::CHAR(64);
$$;

REVOKE ALL ON FUNCTION public.app_current_user_id() FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.app_is_privileged_context() FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_compute_audit_entry_hash(
  BIGINT, UUID, UUID, VARCHAR, UUID, VARCHAR, VARCHAR, VARCHAR, TEXT, JSONB, JSONB, JSONB, VARCHAR, VARCHAR, VARCHAR, TIMESTAMPTZ, CHAR
) FROM PUBLIC, app_login;

GRANT EXECUTE ON FUNCTION public.app_current_user_id() TO app_rw, app_lookup_definer;
GRANT EXECUTE ON FUNCTION public.app_is_privileged_context() TO app_rw, app_lookup_definer;
GRANT EXECUTE ON FUNCTION public.fn_compute_audit_entry_hash(
  BIGINT, UUID, UUID, VARCHAR, UUID, VARCHAR, VARCHAR, VARCHAR, TEXT, JSONB, JSONB, JSONB, VARCHAR, VARCHAR, VARCHAR, TIMESTAMPTZ, CHAR
) TO app_rw, app_audit_definer;

-- ----------------------------------------------------------------------------
-- 3. RECURSIVE JSONB SECRET REDACTION & APPEND-ONLY IMMUTABILITY GUARDS
-- ----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.fn_redact_sensitive_jsonb(p_data JSONB)
RETURNS JSONB
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
  v_type TEXT;
  v_key TEXT;
  v_val JSONB;
  v_out JSONB;
  v_elem JSONB;
BEGIN
  IF p_data IS NULL THEN
    RETURN NULL;
  END IF;

  v_type := jsonb_typeof(p_data);
  IF v_type = 'object' THEN
    v_out := '{}'::jsonb;
    FOR v_key, v_val IN SELECT * FROM jsonb_each(p_data)
    LOOP
      IF lower(v_key) ~ '(password|passwd|pwd|secret|private_key|totp|access_token|refresh_token|api_key|card_number|cvv|cvc|authorization|cookie)' THEN
        v_out := v_out || jsonb_build_object(v_key, '[REDACTED_BY_DB_GUARD]');
      ELSE
        v_out := v_out || jsonb_build_object(v_key, public.fn_redact_sensitive_jsonb(v_val));
      END IF;
    END LOOP;
    RETURN v_out;
  ELSIF v_type = 'array' THEN
    v_out := '[]'::jsonb;
    FOR v_elem IN SELECT * FROM jsonb_array_elements(p_data)
    LOOP
      v_out := v_out || jsonb_build_array(public.fn_redact_sensitive_jsonb(v_elem));
    END LOOP;
    RETURN v_out;
  ELSE
    RETURN p_data;
  END IF;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_touch_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.updated_at := NOW();
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_forbid_append_only_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'Table % is append-only; % is forbidden.', TG_TABLE_NAME, TG_OP
    USING ERRCODE = '55000';
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_audit_logs_jsonb()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.before_state := public.fn_redact_sensitive_jsonb(NEW.before_state);
  NEW.after_state := public.fn_redact_sensitive_jsonb(NEW.after_state);
  NEW.metadata := COALESCE(public.fn_redact_sensitive_jsonb(NEW.metadata), '{}'::jsonb);
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_webhook_jsonb()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.payload_redacted := COALESCE(public.fn_redact_sensitive_jsonb(NEW.payload_redacted), '{}'::jsonb);
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_agent_event_jsonb()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.payload := COALESCE(public.fn_redact_sensitive_jsonb(NEW.payload), '{}'::jsonb);
  RETURN NEW;
END;
$$;

-- ----------------------------------------------------------------------------
-- 4. CONCURRENCY-SAFE LICENSE DEVICE QUOTA & 11-STATE EXECUTION JOB GUARDS
-- ----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.fn_enforce_license_max_devices()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
  v_status VARCHAR(24);
  v_max_devices SMALLINT;
  v_expires_at TIMESTAMPTZ;
  v_active_count INTEGER;
BEGIN
  IF NEW.status = 'ACTIVE' AND (TG_OP = 'INSERT' OR OLD.status <> 'ACTIVE') THEN
    SELECT l.status, l.max_devices, l.expires_at
      INTO v_status, v_max_devices, v_expires_at
      FROM public.licenses AS l
     WHERE l.id = NEW.license_id
       AND l.user_id = NEW.user_id
       FOR UPDATE;

    IF NOT FOUND THEN
      RAISE EXCEPTION 'License % not found for tenant %', NEW.license_id, NEW.user_id
        USING ERRCODE = '23503';
    END IF;

    IF v_status <> 'ACTIVE' OR v_expires_at <= NOW() THEN
      RAISE EXCEPTION 'LICENSE_NOT_ACTIVE: Cannot activate device on non-active or expired license'
        USING ERRCODE = 'P0001';
    END IF;

    SELECT COUNT(*)::INTEGER
      INTO v_active_count
      FROM public.license_activations AS la
     WHERE la.license_id = NEW.license_id
       AND la.status = 'ACTIVE'
       AND la.id <> NEW.id;

    IF v_active_count >= v_max_devices THEN
      RAISE EXCEPTION 'MAX_DEVICES_EXCEEDED: License limit of % active device(s) reached', v_max_devices
        USING ERRCODE = 'P0001';
    END IF;
  END IF;

  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_enforce_execution_job_guards()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
  v_allowed BOOLEAN := FALSE;
BEGIN
  NEW.payload := COALESCE(public.fn_redact_sensitive_jsonb(NEW.payload), '{}'::jsonb);
  NEW.result_summary := public.fn_redact_sensitive_jsonb(NEW.result_summary);

  IF TG_OP = 'INSERT' THEN
    IF NEW.status NOT IN ('CREATED', 'QUEUED') THEN
      RAISE EXCEPTION 'INVALID_INITIAL_JOB_STATUS: %', NEW.status USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status = 'QUEUED' AND NEW.queued_at IS NULL THEN
      NEW.queued_at := NOW();
    END IF;
    RETURN NEW;
  END IF;

  NEW.updated_at := NOW();

  IF NEW.status <> OLD.status THEN
    CASE OLD.status
      WHEN 'CREATED' THEN
        v_allowed := NEW.status IN ('QUEUED', 'CANCELLED', 'EXPIRED');
      WHEN 'QUEUED' THEN
        v_allowed := NEW.status IN ('DELIVERED', 'CANCELLED', 'EXPIRED');
      WHEN 'DELIVERED' THEN
        v_allowed := NEW.status IN ('ACKNOWLEDGED', 'QUEUED', 'CANCELLED', 'EXPIRED');
      WHEN 'ACKNOWLEDGED' THEN
        v_allowed := NEW.status IN ('VALIDATING', 'FAILED', 'CANCELLED', 'EXPIRED');
      WHEN 'VALIDATING' THEN
        v_allowed := NEW.status IN ('EXECUTING', 'FAILED', 'CANCELLED', 'EXPIRED');
      WHEN 'EXECUTING' THEN
        -- Never jump from EXECUTING back to QUEUED or EXPIRED; timeouts enter UNKNOWN!
        v_allowed := NEW.status IN ('SUCCEEDED', 'FAILED', 'UNKNOWN');
      WHEN 'UNKNOWN' THEN
        -- UNKNOWN requires reconciliation before resolving to SUCCEEDED or FAILED!
        v_allowed := NEW.status IN ('SUCCEEDED', 'FAILED');
      ELSE
        -- Terminal states: SUCCEEDED, FAILED, CANCELLED, EXPIRED
        v_allowed := FALSE;
    END CASE;

    IF NOT v_allowed THEN
      RAISE EXCEPTION 'INVALID_JOB_STATE_TRANSITION: % -> %', OLD.status, NEW.status
        USING ERRCODE = 'P0001';
    END IF;

    IF NEW.status = 'QUEUED' AND NEW.queued_at IS NULL THEN
      NEW.queued_at := NOW();
    ELSIF NEW.status = 'DELIVERED' THEN
      NEW.delivered_at := COALESCE(NEW.delivered_at, NOW());
    ELSIF NEW.status = 'ACKNOWLEDGED' THEN
      NEW.acknowledged_at := COALESCE(NEW.acknowledged_at, NOW());
    ELSIF NEW.status = 'EXECUTING' THEN
      NEW.started_at := COALESCE(NEW.started_at, NOW());
      NEW.attempt_count := OLD.attempt_count + 1;
    ELSIF NEW.status = 'UNKNOWN' THEN
      NEW.reconciliation_required := TRUE;
    ELSIF NEW.status IN ('SUCCEEDED', 'FAILED') THEN
      NEW.completed_at := COALESCE(NEW.completed_at, NOW());
      IF OLD.status = 'UNKNOWN' THEN
        NEW.reconciliation_required := FALSE;
        NEW.reconciled_at := COALESCE(NEW.reconciled_at, NOW());
      END IF;
    ELSIF NEW.status IN ('CANCELLED', 'EXPIRED') THEN
      NEW.completed_at := COALESCE(NEW.completed_at, NOW());
    END IF;
  END IF;

  RETURN NEW;
END;
$$;

-- ----------------------------------------------------------------------------
-- 5. SECURITY DEFINER FUNCTIONS OWNED BY app_audit_definer & app_lookup_definer
-- ----------------------------------------------------------------------------
GRANT CREATE ON SCHEMA public TO app_audit_definer, app_lookup_definer;

SET LOCAL ROLE app_audit_definer;

CREATE OR REPLACE FUNCTION public.fn_enforce_audit_log_hash_chain()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  v_last_seq BIGINT;
  v_last_hash CHAR(64);
BEGIN
  -- Acquire transaction-level global advisory lock BEFORE reading global tip (CRIT-01)
  PERFORM pg_catalog.pg_advisory_xact_lock(2026121101);

  SELECT a.seq_no, a.entry_hash
    INTO v_last_seq, v_last_hash
    FROM public.audit_logs AS a
   ORDER BY a.seq_no DESC
   LIMIT 1;

  NEW.seq_no := COALESCE(v_last_seq, 0) + 1;
  NEW.prev_hash := COALESCE(v_last_hash, repeat('0', 64))::CHAR(64);
  IF NEW.created_at IS NULL THEN
    NEW.created_at := clock_timestamp();
  END IF;

  NEW.entry_hash := public.fn_compute_audit_entry_hash(
    NEW.seq_no,
    NEW.id,
    NEW.actor_user_id,
    NEW.actor_role,
    NEW.tenant_user_id,
    NEW.action,
    NEW.target_type,
    NEW.target_id,
    NEW.reason,
    NEW.before_state,
    NEW.after_state,
    NEW.metadata,
    NEW.ip_address,
    NEW.user_agent,
    NEW.request_id,
    NEW.created_at,
    NEW.prev_hash
  );

  RETURN NEW;
END;
$$;

RESET ROLE;

SET LOCAL ROLE app_lookup_definer;

CREATE OR REPLACE FUNCTION public.fn_resolve_user_for_login(p_email TEXT)
RETURNS TABLE(user_id UUID, status VARCHAR)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT u.id AS user_id, u.status
    FROM public.users AS u
   WHERE u.email = lower(btrim(p_email))
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_user_by_verification_token(
  p_token_type VARCHAR,
  p_token_hash CHAR(64)
)
RETURNS TABLE(user_id UUID, token_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT t.user_id, t.id AS token_id
    FROM public.auth_verification_tokens AS t
   WHERE t.token_type = p_token_type
     AND t.token_hash = p_token_hash
     AND t.consumed_at IS NULL
     AND t.expires_at > NOW()
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_user_by_session_refresh_hash(
  p_refresh_token_hash CHAR(64)
)
RETURNS TABLE(user_id UUID, session_id UUID, token_family_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT s.user_id, s.id AS session_id, s.token_family_id
    FROM public.user_sessions AS s
   WHERE s.refresh_token_hash = p_refresh_token_hash
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_device_session_by_refresh_hash(
  p_refresh_token_hash CHAR(64)
)
RETURNS TABLE(user_id UUID, device_id UUID, device_session_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT ds.user_id, ds.device_id, ds.id AS device_session_id
    FROM public.device_sessions AS ds
   WHERE ds.refresh_token_hash = p_refresh_token_hash
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_referrer_by_code(p_referral_code VARCHAR)
RETURNS UUID
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT up.user_id
    FROM public.user_profiles AS up
   WHERE up.referral_code = upper(btrim(p_referral_code))
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_order_tenant(
  p_order_id UUID DEFAULT NULL,
  p_order_number VARCHAR DEFAULT NULL,
  p_provider_checkout_ref VARCHAR DEFAULT NULL
)
RETURNS TABLE(order_id UUID, user_id UUID, subscription_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT o.id AS order_id, o.user_id, o.subscription_id
    FROM public.orders AS o
   WHERE (p_order_id IS NOT NULL AND o.id = p_order_id)
      OR (NULLIF(btrim(p_order_number), '') IS NOT NULL AND o.order_number = NULLIF(btrim(p_order_number), ''))
      OR (
        NULLIF(btrim(p_provider_checkout_ref), '') IS NOT NULL
        AND o.provider_checkout_ref = NULLIF(btrim(p_provider_checkout_ref), '')
      )
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_subscription_tenant_by_provider_ref(
  p_payment_provider_id UUID,
  p_provider_subscription_ref VARCHAR
)
RETURNS TABLE(subscription_id UUID, user_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT s.id AS subscription_id, s.user_id
    FROM public.subscriptions AS s
   WHERE p_payment_provider_id IS NOT NULL
     AND NULLIF(btrim(p_provider_subscription_ref), '') IS NOT NULL
     AND s.payment_provider_id = p_payment_provider_id
     AND s.provider_subscription_ref = NULLIF(btrim(p_provider_subscription_ref), '')
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_resolve_device_tenant(
  p_device_id UUID DEFAULT NULL,
  p_public_key_fingerprint CHAR(64) DEFAULT NULL
)
RETURNS TABLE(device_id UUID, user_id UUID, status VARCHAR)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT d.id AS device_id, d.user_id, d.status
    FROM public.devices AS d
   WHERE (p_device_id IS NOT NULL AND d.id = p_device_id)
      OR (
        NULLIF(btrim(p_public_key_fingerprint), '') IS NOT NULL
        AND d.public_key_fingerprint = NULLIF(btrim(p_public_key_fingerprint), '')
      )
   LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION public.fn_create_desktop_handoff(
  p_id UUID,
  p_handoff_code_hash CHAR(64),
  p_hwid_signal_hash CHAR(64),
  p_provider VARCHAR,
  p_require_email_key BOOLEAN,
  p_expires_at TIMESTAMPTZ
)
RETURNS UUID
LANGUAGE sql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  INSERT INTO public.desktop_auth_handoffs (
    id, handoff_code_hash, hwid_signal_hash, provider, require_email_key, status, expires_at
  )
  VALUES (
    p_id, p_handoff_code_hash, p_hwid_signal_hash, p_provider, p_require_email_key, 'PENDING', p_expires_at
  )
  RETURNING id;
$$;

CREATE OR REPLACE FUNCTION public.fn_complete_desktop_handoff(
  p_handoff_code_hash CHAR(64),
  p_completed_user_id UUID
)
RETURNS BOOLEAN
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
  IF p_completed_user_id IS NULL
     OR (
       (public.app_current_user_id() IS NULL OR p_completed_user_id <> public.app_current_user_id())
       AND NOT public.app_is_privileged_context()
     ) THEN
    RAISE EXCEPTION 'TENANT_ISOLATION_VIOLATION: Cannot complete desktop handoff for another user'
      USING ERRCODE = '42501';
  END IF;

  UPDATE public.desktop_auth_handoffs
     SET status = 'COMPLETED',
         completed_user_id = p_completed_user_id
   WHERE handoff_code_hash = p_handoff_code_hash
     AND status = 'PENDING'
     AND expires_at > NOW();
  RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_consume_desktop_handoff(
  p_handoff_code_hash CHAR(64),
  p_hwid_signal_hash CHAR(64)
)
RETURNS TABLE(handoff_id UUID, status VARCHAR, completed_user_id UUID)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  v_row public.desktop_auth_handoffs%ROWTYPE;
BEGIN
  SELECT *
    INTO v_row
    FROM public.desktop_auth_handoffs AS h
   WHERE h.handoff_code_hash = p_handoff_code_hash
     AND h.hwid_signal_hash = p_hwid_signal_hash
   FOR UPDATE;

  IF NOT FOUND THEN
    RETURN;
  END IF;

  IF v_row.expires_at <= NOW() AND v_row.status IN ('PENDING', 'COMPLETED') THEN
    UPDATE public.desktop_auth_handoffs SET status = 'EXPIRED' WHERE id = v_row.id;
    RETURN QUERY SELECT v_row.id, 'EXPIRED'::VARCHAR, NULL::UUID;
    RETURN;
  END IF;

  IF v_row.status = 'COMPLETED' AND v_row.completed_user_id IS NOT NULL THEN
    UPDATE public.desktop_auth_handoffs
       SET status = 'CONSUMED',
           consumed_at = NOW()
     WHERE id = v_row.id;
    RETURN QUERY SELECT v_row.id, 'CONSUMED'::VARCHAR, v_row.completed_user_id;
    RETURN;
  END IF;

  RETURN QUERY SELECT v_row.id, v_row.status, NULL::UUID;
END;
$$;

RESET ROLE;

REVOKE CREATE ON SCHEMA public FROM app_audit_definer, app_lookup_definer;

-- Lock down EXECUTE permissions on all resolver functions to app_rw ONLY
REVOKE ALL ON FUNCTION public.fn_enforce_audit_log_hash_chain() FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_user_for_login(TEXT) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_user_by_verification_token(VARCHAR, CHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_user_by_session_refresh_hash(CHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_device_session_by_refresh_hash(CHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_referrer_by_code(VARCHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_order_tenant(UUID, VARCHAR, VARCHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_subscription_tenant_by_provider_ref(UUID, VARCHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_resolve_device_tenant(UUID, CHAR) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_create_desktop_handoff(UUID, CHAR, CHAR, VARCHAR, BOOLEAN, TIMESTAMPTZ) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_complete_desktop_handoff(CHAR, UUID) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_consume_desktop_handoff(CHAR, CHAR) FROM PUBLIC, app_login;

GRANT EXECUTE ON FUNCTION public.fn_resolve_user_for_login(TEXT) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_user_by_verification_token(VARCHAR, CHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_user_by_session_refresh_hash(CHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_device_session_by_refresh_hash(CHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_referrer_by_code(VARCHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_order_tenant(UUID, VARCHAR, VARCHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_subscription_tenant_by_provider_ref(UUID, VARCHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_resolve_device_tenant(UUID, CHAR) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_create_desktop_handoff(UUID, CHAR, CHAR, VARCHAR, BOOLEAN, TIMESTAMPTZ) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_complete_desktop_handoff(CHAR, UUID) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_consume_desktop_handoff(CHAR, CHAR) TO app_rw;

-- ----------------------------------------------------------------------------
-- 6. ATTACH TRIGGERS ACROSS TABLES
-- ----------------------------------------------------------------------------

-- updated_at touch triggers
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'users',
    'user_profiles',
    'roles',
    'payment_providers',
    'plans',
    'plan_prices',
    'subscriptions',
    'orders',
    'payment_transactions',
    'payment_provider_customers',
    'entitlements',
    'licenses',
    'devices',
    'license_activations',
    'agents',
    'mt5_accounts',
    'trading_configurations'
  ]
  LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%I_touch_updated_at BEFORE UPDATE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.fn_touch_updated_at();',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

-- Append-only immutability triggers
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'audit_logs',
    'admin_actions',
    'subscription_events',
    'license_events',
    'device_events',
    'execution_job_events',
    'affiliate_credit_events'
  ]
  LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%I_append_only BEFORE UPDATE OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.fn_forbid_append_only_mutation();',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

-- Alphabetical trigger ordering on audit_logs: 01 redacts JSONB BEFORE 02 computes SHA-256 hash chain!
CREATE TRIGGER trg_01_audit_logs_redact
  BEFORE INSERT ON public.audit_logs
  FOR EACH ROW EXECUTE FUNCTION public.fn_redact_audit_logs_jsonb();

CREATE TRIGGER trg_02_audit_logs_hash_chain
  BEFORE INSERT ON public.audit_logs
  FOR EACH ROW EXECUTE FUNCTION public.fn_enforce_audit_log_hash_chain();

CREATE TRIGGER trg_payment_webhook_events_redact
  BEFORE INSERT OR UPDATE ON public.payment_webhook_events
  FOR EACH ROW EXECUTE FUNCTION public.fn_redact_webhook_jsonb();

CREATE TRIGGER trg_agent_events_redact
  BEFORE INSERT OR UPDATE ON public.agent_events
  FOR EACH ROW EXECUTE FUNCTION public.fn_redact_agent_event_jsonb();

CREATE TRIGGER trg_license_activations_max_devices
  BEFORE INSERT OR UPDATE ON public.license_activations
  FOR EACH ROW EXECUTE FUNCTION public.fn_enforce_license_max_devices();

CREATE TRIGGER trg_execution_jobs_guards
  BEFORE INSERT OR UPDATE ON public.execution_jobs
  FOR EACH ROW EXECUTE FUNCTION public.fn_enforce_execution_job_guards();

-- ----------------------------------------------------------------------------
-- 7. ENABLE & FORCE ROW LEVEL SECURITY ON ALL 41 TABLES
-- ----------------------------------------------------------------------------

-- 7.1 Tenant Root: users (1 table)
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users FORCE ROW LEVEL SECURITY;

CREATE POLICY pol_users_select ON public.users
  FOR SELECT TO app_rw
  USING (id = public.app_current_user_id() OR public.app_is_privileged_context());

CREATE POLICY pol_users_insert ON public.users
  FOR INSERT TO app_rw
  WITH CHECK (id = public.app_current_user_id() OR public.app_is_privileged_context());

CREATE POLICY pol_users_update ON public.users
  FOR UPDATE TO app_rw
  USING (id = public.app_current_user_id() OR public.app_is_privileged_context())
  WITH CHECK (id = public.app_current_user_id() OR public.app_is_privileged_context());

CREATE POLICY pol_users_delete ON public.users
  FOR DELETE TO app_rw
  USING (public.app_is_privileged_context());

-- 7.2 user_roles: Tenant can read own roles; ONLY privileged context can mutate roles (1 table)
ALTER TABLE public.user_roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_roles FORCE ROW LEVEL SECURITY;

CREATE POLICY pol_user_roles_select ON public.user_roles
  FOR SELECT TO app_rw
  USING (user_id = public.app_current_user_id() OR public.app_is_privileged_context());

CREATE POLICY pol_user_roles_mutate ON public.user_roles
  FOR ALL TO app_rw
  USING (public.app_is_privileged_context())
  WITH CHECK (public.app_is_privileged_context());

-- 7.3 Standard Tenant-Owned (user_id) Tables (26 tables)
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'user_profiles',
    'user_sessions',
    'auth_verification_tokens',
    'subscriptions',
    'orders',
    'payment_transactions',
    'subscription_events',
    'payment_provider_customers',
    'invoices',
    'payment_refunds',
    'affiliate_credit_events',
    'subscription_entitlement_snapshots',
    'licenses',
    'license_events',
    'devices',
    'device_sessions',
    'license_activations',
    'device_events',
    'agents',
    'mt5_accounts',
    'trading_configurations',
    'agent_heartbeats',
    'agent_events',
    'execution_jobs',
    'execution_job_events',
    'notifications'
  ]
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', t_name);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', t_name);
    EXECUTE format(
      'CREATE POLICY pol_%I_tenant ON public.%I FOR ALL TO app_rw USING (user_id = public.app_current_user_id() OR public.app_is_privileged_context()) WITH CHECK (user_id = public.app_current_user_id() OR public.app_is_privileged_context());',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

-- 7.4 Special Security Tables: desktop_auth_handoffs & audit_logs (2 tables)
ALTER TABLE public.desktop_auth_handoffs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.desktop_auth_handoffs FORCE ROW LEVEL SECURITY;

CREATE POLICY pol_desktop_handoffs_select ON public.desktop_auth_handoffs
  FOR SELECT TO app_rw
  USING (
    (completed_user_id IS NOT NULL AND completed_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_desktop_handoffs_mutate ON public.desktop_auth_handoffs
  FOR ALL TO app_rw
  USING (public.app_is_privileged_context())
  WITH CHECK (public.app_is_privileged_context());

ALTER TABLE public.audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_logs FORCE ROW LEVEL SECURITY;

CREATE POLICY pol_audit_logs_select ON public.audit_logs
  FOR SELECT TO app_rw
  USING (
    (tenant_user_id IS NOT NULL AND tenant_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_audit_logs_insert ON public.audit_logs
  FOR INSERT TO app_rw
  WITH CHECK (
    (
      tenant_user_id IS NOT NULL
      AND tenant_user_id = public.app_current_user_id()
      AND (actor_user_id IS NULL OR actor_user_id = public.app_current_user_id())
    )
    OR public.app_is_privileged_context()
  );

-- 7.5 Privileged-Only Tables: payment_webhook_events & admin_actions (2 tables)
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY['payment_webhook_events', 'admin_actions']
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', t_name);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', t_name);
    EXECUTE format(
      'CREATE POLICY pol_%I_privileged ON public.%I FOR ALL TO app_rw USING (public.app_is_privileged_context()) WITH CHECK (public.app_is_privileged_context());',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

-- 7.6 Global Read-Only Catalog Tables: SELECT open to app_rw, mutations privileged (9 tables)
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'roles',
    'permissions',
    'role_permissions',
    'payment_providers',
    'plans',
    'plan_prices',
    'entitlement_features',
    'entitlements',
    'agent_releases'
  ]
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', t_name);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', t_name);
    EXECUTE format(
      'CREATE POLICY pol_%I_catalog_read ON public.%I FOR SELECT TO app_rw USING (TRUE);',
      t_name,
      t_name
    );
    EXECUTE format(
      'CREATE POLICY pol_%I_catalog_write ON public.%I FOR ALL TO app_rw USING (public.app_is_privileged_context()) WITH CHECK (public.app_is_privileged_context());',
      t_name,
      t_name
    );
  END LOOP;
END
$$;
