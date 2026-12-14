/**
 * UserContext.jsx — VybeFlow Global User State
 *
 * Tracks strikeCount, isVerified (age), isBanned, accountStatus
 * so every component reads from a single source of truth.
 *
 * Usage:
 *   import { UserStateProvider, useUserState } from './UserContext';
 *   // Wrap app root: <UserStateProvider><App /></UserStateProvider>
 *   // Consume:       const { strikeCount, isVerified } = useUserState();
 */

import { createContext, useContext, useState, useEffect, useCallback } from 'react';

/* ─── Context ─────────────────────────────────────────────────────── */
const UserStateContext = createContext(null);

/* ─── Age helper ──────────────────────────────────────────────────── */
function _isAdult(dob) {
  const birth = new Date(dob);
  const today = new Date();
  let age = today.getFullYear() - birth.getFullYear();
  if (today < new Date(today.getFullYear(), birth.getMonth(), birth.getDate())) age--;
  return age >= 18;
}

/* ─── Provider ────────────────────────────────────────────────────── */
export function UserStateProvider({ children }) {
  const [strikeCount,   setStrikeCount]   = useState(0);
  const [isVerified,    setIsVerified]    = useState(false);   /* age-verified */
  const [isBanned,      setIsBanned]      = useState(false);
  const [isSuspended,   setIsSuspended]   = useState(false);
  const [accountStatus, setAccountStatus] = useState('active'); // 'active'|'Warned'|'Suspended'|'Banned'
  const [appealPending, setAppealPending] = useState(false);
  const [loading,       setLoading]       = useState(true);

  /* ── Boot: hydrate from localStorage + server ── */
  useEffect(() => {
    /* Optimistic local read so UI doesn't flash unverified */
    try {
      const localOk = localStorage.getItem('age_gate_passed') === 'true'
                   || localStorage.getItem('vf_age_verified')  === '1';
      if (localOk) setIsVerified(true);
    } catch (_e) { /* private browsing */ }

    /* Server hydration */
    fetch('/api/user/state', { credentials: 'same-origin' })
      .then(r => r.json())
      .then(d => {
        setStrikeCount(d.strikes || 0);
        if (d.is_verified)   setIsVerified(true);
        if (d.is_banned)     { setIsBanned(true);    setAccountStatus('Banned'); }
        if (d.is_suspended)  { setIsSuspended(true); setAccountStatus('Suspended'); }
        if (d.appeal_pending) setAppealPending(true);
        if (!d.is_banned && !d.is_suspended && (d.strikes || 0) > 0)
          setAccountStatus('Warned');
      })
      .catch(() => { /* offline / unauthed — keep defaults */ })
      .finally(() => setLoading(false));
  }, []);

  /* ── verifyAge: client-side DOB check + server save ─────────────── */
  const verifyAge = useCallback(async (dob) => {
    if (!_isAdult(dob)) return { ok: false, error: 'You must be 18 or older.' };

    try {
      const resp = await fetch('/api/age-verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ dob }),
      });
      const data = await resp.json().catch(() => ({ ok: true }));

      if (data.ok || data.verified || data.adult_verified) {
        setIsVerified(true);
        try {
          localStorage.setItem('age_gate_passed', 'true');
          localStorage.setItem('vf_age_verified', '1');
        } catch (_e) {}
        return { ok: true };
      }
      return { ok: false, error: data.error || 'Verification failed.' };
    } catch (_e) {
      /* Network error — trust client-side check */
      setIsVerified(true);
      try { localStorage.setItem('age_gate_passed', 'true'); } catch (_e2) {}
      return { ok: true };
    }
  }, []);

  /* ── addStrike: POSTs violation to backend, updates state ────────── */
  const addStrike = useCallback(async (text = '') => {
    try {
      const resp = await fetch('/api/moderate_content', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ text: text || 'policy_violation', media_name: '' }),
      });
      const data = await resp.json().catch(() => ({}));

      if (data.banned || data.suspended) {
        setIsBanned(true);
        setAccountStatus('Banned');
        setStrikeCount(3);
      } else if (data.warning) {
        const newStrikes = data.warning.warning_number || (strikeCount + 1);
        setStrikeCount(newStrikes);
        if (newStrikes < 3) setAccountStatus('Warned');
      }
      return data;
    } catch (_e) {
      return {};
    }
  }, [strikeCount]);

  /* ── submitAppeal ────────────────────────────────────────────────── */
  const submitAppeal = useCallback(async (reason) => {
    const resp = await fetch('/api/appeal/strike', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ reason }),
    });
    const data = await resp.json().catch(() => ({ ok: false }));
    if (data.ok) setAppealPending(true);
    return data;
  }, []);

  /* ── runHateSpeechPreflight: call before any publish ─────────────── */
  const runHateSpeechPreflight = useCallback(async (text, mediaName = '') => {
    if (!text || !text.trim()) return { allowed: true };
    const resp = await fetch('/api/moderate_content', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ text: text.trim(), media_name: mediaName }),
    });
    const data = await resp.json().catch(() => ({ ok: true }));

    /* Req 3 — Hate Speech: update state if strike returned */
    if (data.banned || (data.suspended && data.appeal_available)) {
      setIsBanned(true); setAccountStatus('Banned'); setStrikeCount(3);
      return { allowed: false, banned: true, data };
    }
    if (data.auto_deleted && data.warning) {
      const newStrikes = data.warning.warning_number || (strikeCount + 1);
      setStrikeCount(newStrikes);
      if (newStrikes < 3) setAccountStatus('Warned');
      return { allowed: false, hateSpeech: true, warning: data.warning, data };
    }
    if (data.ok === false) {
      return { allowed: false, data };
    }
    return { allowed: true, data };
  }, [strikeCount]);

  return (
    <UserStateContext.Provider value={{
      /* ── State ── */
      strikeCount,
      isVerified,
      isBanned,
      isSuspended,
      accountStatus,
      appealPending,
      loading,
      /* ── Actions ── */
      verifyAge,
      addStrike,
      submitAppeal,
      runHateSpeechPreflight,
      /* ── Manual setters (for advanced use) ── */
      setIsVerified,
      setAppealPending,
    }}>
      {children}
    </UserStateContext.Provider>
  );
}

/* ─── Consumer hook ───────────────────────────────────────────────── */
export function useUserState() {
  const ctx = useContext(UserStateContext);
  if (!ctx) throw new Error('useUserState must be used inside <UserStateProvider>');
  return ctx;
}
