import { useState, useEffect, useRef } from 'react';

/* UserContext is optional — falls back gracefully if not wrapped */
let _useUserState = null;
try { _useUserState = require('./UserContext').useUserState; } catch (_e) {}

const LS_KEY        = 'age_gate_passed';
/* Req 1 — spring cubic-bezier for pop-out feel, matching design spec */
const POP_TRANSITION = 'transform 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275),'
                     + 'box-shadow 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275),'
                     + 'filter 0.3s ease';

/**
 * StoryPlayer — scorched-earth rewrite (v2)
 *
 * Props:
 *   src         {string}   Video URL
 *   poster      {string}   Thumbnail image URL
 *   isSensitive {boolean}  True → blur + age gate until verified
 *   username    {string}   Display handle shown on card
 *   style       {object}   Optional container overrides
 */
export default function StoryPlayer({ src, poster, isSensitive = false, username = '', style }) {
  const videoRef  = useRef(null);

  /* Use UserContext if available; fall back to local state */
  const _ctx = typeof _useUserState === 'function' ? _useUserState() : null;

  /* ── Req 1 — Pop-Out Hover state ── */
  const [isHovered,  setIsHovered]  = useState(false);

  /* ── Age verification state ── */
  const [isVerified, setIsVerified] = useState(() => {
    /* Initialiser reads localStorage immediately so no flash */
    if (_ctx && (_ctx.isVerified || _ctx.isAgeOkLocal)) return true;
    try { return localStorage.getItem(LS_KEY) === 'true'
               || localStorage.getItem('vf_age_verified') === '1'; }
    catch (_e) { return false; }
  });
  const [dob,        setDob]        = useState('');
  const [dobErr,     setDobErr]     = useState('');

  useEffect(() => {
    if (localStorage.getItem(LS_KEY) === 'true') {
      setIsVerified(true);
    }
  }, []);

  /* Sync with UserContext if it becomes verified externally */
  useEffect(() => {
    if (_ctx && (_ctx.isVerified || _ctx.isAgeOkLocal) && !isVerified) {
      setIsVerified(true);
    }
  }, [_ctx?.isVerified, _ctx?.isAgeOkLocal]);

  /* ─────────────────────────────────────────────────────────────────────────
     Req 4 — VERIFY WALL: if sensitive and unverified, render a full
     replacement div so the <video> never even loads in the background.
  ───────────────────────────────────────────────────────────────────────── */
  if (isSensitive && !isVerified) {
    return (
      <VerifyWall
        username={username}
        style={style}
        onVerified={() => setIsVerified(true)}
      />
    );
  }

  /* ─────────────────────────────────────────────────────────────────────────
     Req 2 — FORCE-HOVER LOGIC: direct ref play/pause, muted forced in JS
  ───────────────────────────────────────────────────────────────────────── */
  function handleMouseEnter() {
    setIsHovered(true);
    const vid = videoRef.current;
    if (!vid) return;
    vid.muted = true;           /* force-set in code, not just HTML — Req 2 */
    vid.play().catch(err => console.log('Autoplay blocked:', err));
  }

  /* Facebook feel: pause AND reset currentTime on leave */
  function handleMouseLeave() {
    setIsHovered(false);
    const vid = videoRef.current;
    if (!vid) return;
    vid.pause();
    vid.currentTime = 0;
  }

  /* ─────────────────────────────────────────────────────────────────────────
     Req 3 — CSS HAMMER: inline style, highest priority, no class dependency
  ───────────────────────────────────────────────────────────────────────── */
  const videoInlineStyle = {
    display: 'block',
    width: '100%',
    height: '100%',
    objectFit: 'cover',
    filter: isSensitive ? 'blur(60px) brightness(0.4)' : 'none',
    transition: 'filter 0.3s ease',
  };

  /* Req 1 — Pop-Out Hover: scale(1.15) + z-index + cubic-bezier spring */
  const containerStyle = {
    position: 'relative',
    display: 'inline-block',
    width: '100%',
    height: '100%',
    borderRadius: '14px',
    overflow: isHovered ? 'visible' : 'hidden',
    cursor: 'pointer',
    /* Req 1 — spring pop */
    transform: isHovered ? 'scale(1.15) translateY(-4px)' : 'translateZ(0)',
    zIndex: isHovered ? 200 : 'auto',
    boxShadow: isHovered
      ? '0 24px 64px rgba(0,0,0,.7), 0 0 40px rgba(255,149,0,.4)'
      : '0 8px 24px rgba(0,0,0,.4)',
    transition: POP_TRANSITION,
    ...style,
  };

  return (
    <div style={containerStyle} onMouseEnter={handleMouseEnter} onMouseLeave={handleMouseLeave}>
      {/*
        Req 1 — THE MUTED MANDATE:
        muted, playsInline, loop, preload="metadata" all hard-coded as HTML attrs.
        muted is ALSO set programmatically in handleMouseEnter (double guarantee).
      */}
      <video
        ref={videoRef}
        src={src}
        poster={poster}
        muted
        playsInline
        loop
        preload="metadata"
        style={videoInlineStyle}
      />

      {username && (
        <div style={{
          position: 'absolute', bottom: 8, left: 0, right: 0,
          textAlign: 'center', zIndex: 4,
          fontSize: 12, fontWeight: 800, color: '#fff',
          textShadow: '0 1px 4px rgba(0,0,0,.8)',
          pointerEvents: 'none',
        }}>
          @{username}
        </div>
      )}
    </div>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   VerifyWall — completely replaces the video so it never loads until verified.
   Req 4 + Z-Index War (z-index: 999999 !important via inline style string).
───────────────────────────────────────────────────────────────────────────── */
function VerifyWall({ username, style, onVerified }) {
  const [dob,    setDob]    = useState('');
  const [dobErr, setDobErr] = useState('');

  const maxDob = (() => {
    const d = new Date();
    d.setFullYear(d.getFullYear() - 18);
    return d.toISOString().split('T')[0];
  })();

  function isAdult(dobStr) {
    const birth = new Date(dobStr);
    const today = new Date();
    let age = today.getFullYear() - birth.getFullYear();
    if (today < new Date(today.getFullYear(), birth.getMonth(), birth.getDate())) age--;
    return age >= 18;
  }

  function handleSubmit(e) {
    e.preventDefault();
    setDobErr('');
    if (!dob) { setDobErr('Please enter your date of birth.'); return; }
    if (!isAdult(dob)) {
      setDobErr('You must be 18 or older to view this content.');
      return; /* keep wall up — content stays locked */
    }
    localStorage.setItem(LS_KEY, 'true');
    onVerified();
  }

  /* Outer wall — replaces the video entirely (no video loads behind this) */
  const wallStyle = {
    position: 'relative',
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    width: '100%',
    height: '100%',
    borderRadius: '14px',
    background: 'rgba(0,0,0,0.92)',
    overflow: 'hidden',
    ...style,
  };

  /* Z-Index War: 999999 as inline style string with !important via cssText trick */
  const modalStyle = {
    position: 'fixed',
    inset: 0,
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    background: 'rgba(0,0,0,0.85)',
    backdropFilter: 'blur(12px)',
    padding: '20px',
    boxSizing: 'border-box',
    fontFamily: 'system-ui, sans-serif',
  };

  /* We need z-index: 999999 !important — use a ref to setProperty */
  const modalRef = useRef(null);
  useEffect(() => {
    if (modalRef.current) {
      modalRef.current.style.setProperty('z-index', '999999', 'important');
    }
  }, []);

  const boxStyle = {
    background: 'linear-gradient(160deg, rgba(20,10,35,.99), rgba(12,8,22,1))',
    border: '1.5px solid rgba(255,149,0,.45)',
    borderRadius: '22px',
    padding: '30px 26px',
    maxWidth: '320px',
    width: '100%',
    color: '#fff',
    textAlign: 'center',
    boxShadow: '0 16px 60px rgba(0,0,0,.7), 0 0 40px rgba(255,100,0,.15)',
  };

  const inputStyle = {
    width: '100%',
    padding: '10px 14px',
    borderRadius: '10px',
    border: '1.5px solid rgba(255,149,0,.35)',
    background: 'rgba(255,149,0,.07)',
    color: '#fff',
    fontSize: 15,
    margin: '10px 0 4px',
    boxSizing: 'border-box',
    colorScheme: 'dark',
    outline: 'none',
  };

  const confirmStyle = {
    width: '100%',
    padding: '11px',
    marginTop: '10px',
    borderRadius: '999px',
    border: 'none',
    background: 'linear-gradient(135deg, #ff8c00, #ff4500)',
    color: '#fff',
    fontWeight: 900,
    fontSize: 15,
    cursor: 'pointer',
    boxShadow: '0 0 18px rgba(255,100,0,.4)',
  };

  return (
    <div style={wallStyle}>
      {/* Blurred placeholder so the card area isn't just black */}
      <div style={{
        position: 'absolute', inset: 0,
        background: 'linear-gradient(135deg, rgba(255,80,0,.18), rgba(80,0,80,.22))',
        backdropFilter: 'blur(4px)',
      }} />

      {/* Icon + hint inside the card itself */}
      <div style={{ position: 'relative', zIndex: 2, textAlign: 'center', pointerEvents: 'none' }}>
        <div style={{ fontSize: 36 }}>🔞</div>
        <div style={{ fontSize: 11, fontWeight: 800, color: 'rgba(255,255,255,.55)', marginTop: 6 }}>
          Tap to verify age
        </div>
      </div>

      {/* Full-screen verify modal — z-index 999999 !important via useEffect ref */}
      <div ref={modalRef} style={modalStyle}>
        <div style={boxStyle}>
          <div style={{ fontSize: 40, marginBottom: 8 }}>🔞</div>
          <h2 style={{ margin: '0 0 6px', fontSize: 18, fontWeight: 900 }}>Age Verification</h2>
          <p style={{ margin: '0 0 18px', fontSize: 13, color: 'rgba(255,255,255,.5)', lineHeight: 1.55 }}>
            This story contains adult content.<br />
            You must be <strong>18 or older</strong> to view it.
          </p>

          <form onSubmit={handleSubmit}>
            <label style={{
              display: 'block', textAlign: 'left',
              fontSize: 11, fontWeight: 800,
              color: 'rgba(255,149,0,.9)', marginBottom: 4,
              textTransform: 'uppercase', letterSpacing: '.06em',
            }}>
              Date of Birth
            </label>
            <input
              type="date"
              value={dob}
              max={maxDob}
              onChange={e => setDob(e.target.value)}
              style={inputStyle}
              autoComplete="bday"
            />
            {dobErr && (
              <div style={{ color: '#ff6060', fontSize: 12, minHeight: 18, marginBottom: 4 }}>
                {dobErr}
              </div>
            )}
            <p style={{ fontSize: 10, color: 'rgba(255,255,255,.28)', textAlign: 'left', margin: '6px 0 0', lineHeight: 1.5 }}>
              By continuing you confirm you are 18+. Your DOB is only used for age
              verification and is stored locally on this device.
            </p>
            <button type="submit" style={confirmStyle}>Confirm Age &amp; View</button>
          </form>
        </div>
      </div>

      {username && (
        <div style={{
          position: 'absolute', bottom: 8, left: 0, right: 0,
          textAlign: 'center', zIndex: 3,
          fontSize: 12, fontWeight: 800, color: '#fff',
          textShadow: '0 1px 4px rgba(0,0,0,.8)',
          pointerEvents: 'none',
        }}>
          @{username}
        </div>
      )}
    </div>
  );
}
