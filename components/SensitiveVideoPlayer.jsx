import { useState, useEffect, useRef } from 'react';

const RESTRICTED_STATUSES = new Set(['adult', 'nudity']);
const LS_KEY = 'age_verified';

/**
 * SensitiveVideoPlayer
 *
 * Props:
 *  src           {string}  – Video URL
 *  contentStatus {string}  – e.g. 'clean' | 'adult' | 'nudity'
 *  poster        {string}  – Optional thumbnail
 *  style         {object}  – Optional container style overrides
 */
export default function SensitiveVideoPlayer({ src, contentStatus = 'clean', poster, style }) {
  const videoRef = useRef(null);

  const isRestricted = RESTRICTED_STATUSES.has(contentStatus);

  const [isHovering, setIsHovering]   = useState(false);
  const [isVerified, setIsVerified]   = useState(
    () => localStorage.getItem(LS_KEY) === 'true'
  );
  const [showAgeGate, setShowAgeGate] = useState(false);

  /* DOB form state */
  const [dob, setDob]       = useState('');
  const [dobError, setDobError] = useState('');

  /* Play / pause side-effects driven by hover + verified states */
  useEffect(() => {
    const vid = videoRef.current;
    if (!vid) return;

    const shouldPlay = isHovering && (!isRestricted || isVerified);
    if (shouldPlay) {
      vid.play().catch(() => { /* autoplay blocked — silent */ });
    } else {
      vid.pause();
    }
  }, [isHovering, isVerified, isRestricted]);

  /* ── Event handlers ── */

  function handleMouseEnter() {
    setIsHovering(true);
    if (isRestricted && !isVerified) {
      setShowAgeGate(true);
    }
  }

  function handleMouseLeave() {
    setIsHovering(false);
    setShowAgeGate(false);
    setDob('');
    setDobError('');
  }

  function handleAgeSubmit(e) {
    e.preventDefault();
    setDobError('');

    if (!dob) {
      setDobError('Please enter your date of birth.');
      return;
    }

    const birthYear  = new Date(dob).getFullYear();
    const currentYear = new Date().getFullYear();
    const age = currentYear - birthYear;

    if (age < 18) {
      setDobError('You must be 18 or older to view this content.');
      return;
    }

    localStorage.setItem(LS_KEY, 'true');
    setIsVerified(true);
    setShowAgeGate(false);
    setDob('');
  }

  /* ── Derived presentation values ── */
  const blurActive  = isRestricted && !isVerified;
  const maxDobValue = (() => {
    const d = new Date();
    d.setFullYear(d.getFullYear() - 18);
    return d.toISOString().split('T')[0]; // YYYY-MM-DD
  })();

  /* ── Styles ── */
  const containerStyle = {
    position: 'relative',
    display: 'inline-block',
    borderRadius: '12px',
    overflow: 'hidden',
    ...style,
  };

  const videoStyle = {
    display: 'block',
    width: '100%',
    height: '100%',
    objectFit: 'cover',
    filter: blurActive ? 'blur(30px)' : 'none',
    transition: 'filter 0.3s ease',
  };

  const overlayStyle = {
    position: 'absolute',
    inset: 0,
    zIndex: 10,
    display: 'flex',
    flexDirection: 'column',
    alignItems: 'center',
    justifyContent: 'center',
    background: 'rgba(0, 0, 0, 0.72)',
    backdropFilter: 'blur(4px)',
    padding: '24px',
    boxSizing: 'border-box',
  };

  const boxStyle = {
    background: 'linear-gradient(160deg, rgba(20,10,35,.98), rgba(12,8,22,.99))',
    border: '1.5px solid rgba(255,149,0,.35)',
    borderRadius: '20px',
    padding: '28px 30px',
    width: '100%',
    maxWidth: '320px',
    color: '#fff',
    fontFamily: 'system-ui, sans-serif',
  };

  const inputStyle = {
    width: '100%',
    padding: '10px 12px',
    borderRadius: '10px',
    border: '1.5px solid rgba(255,149,0,.3)',
    background: 'rgba(255,149,0,.06)',
    color: '#fff',
    colorScheme: 'dark',
    fontSize: '14px',
    marginTop: '10px',
    marginBottom: '6px',
    boxSizing: 'border-box',
  };

  const confirmBtnStyle = {
    width: '100%',
    padding: '10px',
    borderRadius: '999px',
    border: 'none',
    background: 'linear-gradient(135deg, #ff8c00, #ff4500)',
    color: '#fff',
    fontWeight: '800',
    fontSize: '14px',
    cursor: 'pointer',
    marginTop: '10px',
  };

  const cancelBtnStyle = {
    width: '100%',
    padding: '8px',
    borderRadius: '999px',
    border: '1px solid rgba(255,255,255,.15)',
    background: 'transparent',
    color: 'rgba(255,255,255,.55)',
    fontWeight: '600',
    fontSize: '13px',
    cursor: 'pointer',
    marginTop: '8px',
  };

  const errorStyle = {
    color: '#ff6b6b',
    fontSize: '12px',
    marginTop: '6px',
    minHeight: '16px',
  };

  const badgeStyle = {
    position: 'absolute',
    top: '10px',
    left: '10px',
    zIndex: 5,
    padding: '4px 10px',
    borderRadius: '999px',
    background: 'rgba(0,0,0,.55)',
    border: '1px solid rgba(255,180,0,.35)',
    color: '#ffb400',
    fontSize: '10px',
    fontWeight: '900',
    letterSpacing: '.1em',
    pointerEvents: 'none',
  };

  return (
    <div
      style={containerStyle}
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      <video
        ref={videoRef}
        src={src}
        poster={poster}
        muted
        loop
        playsInline
        preload="metadata"
        style={videoStyle}
      />

      {/* Restricted badge (always visible when blurred so user knows why) */}
      {blurActive && (
        <div style={badgeStyle}>🔞 RESTRICTED</div>
      )}

      {/* Age-gate overlay */}
      {showAgeGate && (
        <div style={overlayStyle}>
          <div style={boxStyle}>
            <div style={{ fontSize: '32px', textAlign: 'center' }}>🔞</div>
            <h3 style={{ margin: '10px 0 4px', fontSize: '16px', fontWeight: '800', textAlign: 'center' }}>
              Age Verification Required
            </h3>
            <p style={{ fontSize: '12px', color: 'rgba(255,255,255,.55)', textAlign: 'center', margin: '0 0 8px' }}>
              This content is restricted to adults.<br />Enter your date of birth to continue.
            </p>

            <form onSubmit={handleAgeSubmit}>
              <label style={{ fontSize: '12px', color: 'rgba(255,255,255,.7)', fontWeight: '700' }}>
                Date of Birth
              </label>
              <input
                type="date"
                value={dob}
                max={maxDobValue}
                onChange={(e) => setDob(e.target.value)}
                style={inputStyle}
                autoComplete="bday"
              />
              {dobError && <div style={errorStyle}>{dobError}</div>}

              <button type="submit" style={confirmBtnStyle}>
                Confirm Age
              </button>
            </form>

            <button
              type="button"
              style={cancelBtnStyle}
              onClick={() => { setShowAgeGate(false); setDob(''); setDobError(''); }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
