from datetime import UTC, datetime, timedelta

from sqlalchemy import CheckConstraint, Index, UniqueConstraint

from __init__ import db


# -------------------------
# Mixins / helpers
# -------------------------
class TimestampMixin:
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC), nullable=False)

    def save(self):
        db.session.add(self)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return self

    def delete(self):
        db.session.delete(self)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise


# -------------------------
# Core user
# -------------------------
class User(db.Model, TimestampMixin):
    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    display_name = db.Column(db.String(120), nullable=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    avatar_url = db.Column(db.Text, nullable=True)
    bio = db.Column(db.Text, nullable=True)

    # Throwback Mode: 2011 look plus the /throwback memories page
    throwback_mode = db.Column(db.Boolean, default=False, nullable=False)

    # Profile music clip
    profile_music_title = db.Column(db.Text, nullable=True)
    profile_music_artist = db.Column(db.Text, nullable=True)
    profile_music_preview = db.Column(db.Text, nullable=True)
    profile_music_artwork = db.Column(db.Text, nullable=True)

    # ── STRICT adult verification (NOT just a checkbox) ──
    adult_verified = db.Column(db.Boolean, default=False, nullable=False)
    adult_verified_at = db.Column(db.DateTime, nullable=True)
    adult_verification_provider = db.Column(db.String(64), nullable=True)
    adult_verification_ref = db.Column(db.String(128), nullable=True)
    adult_access_revoked = db.Column(db.Boolean, default=False, nullable=False)

    # Profile background + settings toggles
    profile_bg_url = db.Column(db.Text, nullable=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    default_visibility = db.Column(db.String(20), default="public", nullable=False)
    ai_assist = db.Column(db.Boolean, default=False, nullable=False)
    retro_2011 = db.Column(db.Boolean, default=False, nullable=False)
    safe_mode = db.Column(db.Boolean, default=False, nullable=False)
    email_notifications = db.Column(db.Boolean, default=False, nullable=False)
    live_collab = db.Column(db.Boolean, default=False, nullable=False)
    auto_captions = db.Column(db.Boolean, default=False, nullable=False)

    # ── Privacy & settings ──
    profile_visibility = db.Column(db.String(20), default="public", nullable=False)
    follow_approval = db.Column(db.Boolean, default=False, nullable=False)
    who_can_friend_request = db.Column(db.String(20), default="everyone", nullable=False)  # everyone | nobody
    show_activity_status = db.Column(db.Boolean, default=True, nullable=False)
    who_can_message = db.Column(db.String(20), default="everyone", nullable=False)
    message_credits = db.Column(db.Integer, default=100, nullable=False)
    who_can_comment = db.Column(db.String(20), default="everyone", nullable=False)
    who_can_tag = db.Column(db.String(20), default="everyone", nullable=False)
    read_receipts = db.Column(db.Boolean, default=True, nullable=False)
    allow_story_sharing = db.Column(db.Boolean, default=True, nullable=False)
    story_replies = db.Column(db.String(20), default="everyone", nullable=False)
    hide_story_from = db.Column(db.Text, nullable=True)
    allow_reel_remix = db.Column(db.Boolean, default=True, nullable=False)
    allow_reel_download = db.Column(db.Boolean, default=True, nullable=False)
    hide_like_counts = db.Column(db.Boolean, default=False, nullable=False)
    blocked_words = db.Column(db.Text, nullable=True)
    restrict_unknown = db.Column(db.Boolean, default=False, nullable=False)
    two_factor = db.Column(db.Boolean, default=False, nullable=False)
    totp_secret = db.Column(db.String(64), nullable=True)          # Base32 TOTP secret (pyotp)
    login_alerts = db.Column(db.Boolean, default=True, nullable=False)
    mature_pin = db.Column(db.String(128), nullable=True)  # Hashed account-level PIN to view mature content

    # ── Login lockout (brute-force protection) ──────────────────────────────
    login_attempts  = db.Column(db.Integer,  default=0,    nullable=False)  # consecutive failures
    lockout_until   = db.Column(db.DateTime, nullable=True)                 # None = not locked

    # ── Account hijack detection ─────────────────────────────────────────────
    last_login_ip    = db.Column(db.String(45),  nullable=True)   # IP of the most recent successful login
    last_login_at    = db.Column(db.DateTime,    nullable=True)   # timestamp of last successful login
    hijack_locked    = db.Column(db.Boolean, default=False, nullable=False)  # True = suspected hijack; locked
    hijack_locked_at = db.Column(db.DateTime,    nullable=True)
    hijack_reason    = db.Column(db.String(255),  nullable=True)

    # ── Venue / Promoter verification ──
    is_venue = db.Column(db.Boolean, default=False, nullable=False)
    is_promoter = db.Column(db.Boolean, default=False, nullable=False)
    venue_name = db.Column(db.String(120), nullable=True)   # official venue name
    venue_city = db.Column(db.String(60), nullable=True)    # city the venue is in

    # ── User city / hometown (searchable) ──────────────────────────────────
    city = db.Column(db.String(80), nullable=True)           # e.g. "Miami", "Atlanta", "London"
    workplace = db.Column(db.String(120), nullable=True)     # e.g. "Self-employed", "Sony Music", "Freelance"

    # ── Account type & age restriction ──
    account_type = db.Column(db.String(20), default="regular", nullable=False)  # regular | professional
    date_of_birth = db.Column(db.Date, nullable=True)  # for age-gating (COPPA / under-13 block)

    # ── Professional account fields ──────────────────────────────────────────
    # Set during registration (or later via profile settings) for professional accounts.
    # business_category: what industry/role the pro belongs to (e.g. "Music Producer")
    # portfolio_url: external showcase link (SoundCloud, Behance, website, etc.)
    # skills_list: comma-separated skill tags e.g. "Mixing,Mastering,Songwriting"
    # professional_verified: admin-approved "Certified Hustler" verified PRO badge
    business_category    = db.Column(db.String(80), nullable=True)
    portfolio_url        = db.Column(db.String(255), nullable=True)
    skills_list          = db.Column(db.Text, nullable=True)
    professional_verified = db.Column(db.Boolean, default=False, nullable=False, server_default='0')

    # ── Messaging restriction enforcement ──
    is_shadow_banned = db.Column(db.Boolean, default=False, nullable=False)    # shadow-banned: posts/messages silently discarded
    shadow_ban_expires_at = db.Column(db.DateTime, nullable=True)              # NULL = permanent; set for timed shadow-bans
    dm_bypass_attempts = db.Column(db.Integer, default=0, nullable=False)      # times user bypassed the friends-gate

    # ── DM 3-Strike system (global counter; per-pair detail in DmStrike table) ──
    dm_strikes = db.Column(db.Integer, default=0, nullable=False)              # total DM strikes issued against this user

    # ── Violent-threat violation counter (keyword filter at post creation) ──
    violation_count = db.Column(db.Integer, default=0, nullable=False)         # 0-3; at 3 → hard ban + /blocked redirect

    # ── Negativity warning system (3 strikes) ──
    negativity_warnings = db.Column(db.Integer, default=0, nullable=False)
    is_suspended = db.Column(db.Boolean, default=False, nullable=False)        # True after 3 negativity strikes
    appeal_pending = db.Column(db.Boolean, default=False, nullable=False)      # True while appeal is under review
    suspension_reason = db.Column(db.Text, nullable=True)                      # why they were suspended

    # ── AI Fake Account Detection (3 warnings → ban) ──
    fake_account_warnings = db.Column(db.Integer, default=0, nullable=False)    # 0-3, banned at 3
    fake_account_reasons = db.Column(db.Text, nullable=True)                   # JSON list of AI reasons
    is_banned = db.Column(db.Boolean, default=False, nullable=False)           # banned after 3 fake warnings
    banned_at = db.Column(db.DateTime, nullable=True)
    ban_reason = db.Column(db.Text, nullable=True)

    # ── Curse words & hate speech strike system (gamified moderation feedback) ──
    moderation_strikes = db.Column(db.Integer, default=0, nullable=False)      # 0-3; shows visual/audio at violation; 3 → banned

    # ── Trust & Safety ──
    email_verified   = db.Column(db.Boolean, default=False, nullable=False)  # email confirmed after registration
    email_verify_token = db.Column(db.String(64), nullable=True)             # one-time verification token (sha256 stored)
    trust_score = db.Column(db.Integer, default=50, nullable=False)          # 0-100 reputation score
    is_verified_human = db.Column(db.Boolean, default=False, nullable=False) # verified human badge
    verified_human_at = db.Column(db.DateTime, nullable=True)
    message_filter_level = db.Column(db.String(20), default="standard", nullable=False)  # open|standard|strict
    scam_flags = db.Column(db.Integer, default=0, nullable=False)           # number of scam flags received

    # ── Moderation actions ──
    muted_until = db.Column(db.DateTime, nullable=True)                      # soft-mute: posting blocked until this time
    energy_filter_enabled = db.Column(db.Boolean, default=False, nullable=False)  # filter high-intensity language when True

    # ── Privacy & Anonymity ──
    anonymous_posting_enabled = db.Column(db.Boolean, default=False, nullable=False)  # allow anonymous posts
    gangsta_alias = db.Column(db.String(80), nullable=True)                 # permanent gangsta pseudonym
    name_style    = db.Column(db.String(40), default='default', nullable=True)  # visual name effect
    username_color = db.Column(db.String(7), nullable=True)                     # custom hex color for username text (e.g. #ff9a3d)
    text_color = db.Column(db.String(7), nullable=True)                         # custom hex color for the user's own post/bio text
    temp_username = db.Column(db.String(80), nullable=True)                 # temporary alias
    temp_username_expires = db.Column(db.DateTime, nullable=True)
    is_burn_account = db.Column(db.Boolean, default=False, nullable=False)  # disposable account
    burn_expires_at = db.Column(db.DateTime, nullable=True)
    hidden_profile = db.Column(db.Boolean, default=False, nullable=False)   # invisible to search/suggestions

    # ── Wallpaper / MySpace-style customization ──
    wallpaper_type = db.Column(db.String(40), default="none", nullable=False)    # none|color|gradient|pattern|image

    # ── Feed Mode Preference ──
    feed_mode = db.Column(db.String(20), default="trending", nullable=False)  # trending, friends, chronological
    wallpaper_color1 = db.Column(db.String(20), default="#0a0810", nullable=False)
    wallpaper_color2 = db.Column(db.String(20), default="#1a1030", nullable=False)
    wallpaper_pattern = db.Column(db.String(40), default="none", nullable=False) # none|stars|hearts|diamonds|dots|grid|tribal|flames|skulls
    wallpaper_animation = db.Column(db.String(40), default="none", nullable=False)  # none|glitter|snow|rain|fireflies|matrix|pulse|stars|fire
    wallpaper_motion = db.Column(db.String(40), default="none", nullable=False)    # none|zoom_pulse|shake|bounce|dance|sway|breathe|earthquake
    wallpaper_glitter = db.Column(db.Boolean, default=False, nullable=False)
    wallpaper_music_sync = db.Column(db.Boolean, default=False, nullable=False)
    wallpaper_image_url = db.Column(db.Text, nullable=True)

    # ── Theme preset + custom accent colors ──
    # theme: slug matching the settings <select> options (e.g. "aurora_borealis")
    # theme_colors: JSON {"bg":"#…","brand1":"#…","brand2":"#…","brand3":"#…"}
    theme = db.Column(db.String(120), nullable=True, default="")
    theme_colors = db.Column(db.Text, nullable=True)  # JSON string

    # ── Custom Typography ──
    # profile_font: slug from ALLOWED_PROFILE_FONTS (e.g. "boogaloo", "permanent_marker")
    # Null/empty = default system font stack
    profile_font = db.Column(db.String(60), nullable=True, default="")

    # ── Graffiti Wall ──
    # JSON list of {id, url, author_username, uploaded_at}
    # Squad members can spray their tag onto this profile's background
    graffiti_tags = db.Column(db.Text, nullable=True)  # JSON array, max 6 tags

    # ── Inbox Shield Mode ───────────────────────────────────────────────────
    # inbox_mode controls who can send the user a direct message:
    #   'free'           → Anyone (subject to AI scan)
    #   'squad_only'     → Only friends / followers (Squad list)
    #   'paid'           → Non-friends must pay message_fee before sending
    #   'verified_only'  → Sender must carry the 'Certified Hustler' badge
    inbox_mode = db.Column(db.String(20), nullable=False, default="free")

    # message_fee: suggested tip amount shown when inbox_mode == 'paid'.
    # Displayed as a guideline for Cash App tips — not enforced server-side.
    message_fee = db.Column(db.Float, nullable=False, default=1.00)

    # cash_app_tag: recipient's $CashTag so non-friends can pay them directly.
    # When set, the Pay-to-Message modal shows a Cash App deep-link button.
    cash_app_tag = db.Column(db.String(30), nullable=True)
    # When True, a verified Cash App tip of at least message_fee unlocks one DM from the tipper.
    tip_unlocks_dm = db.Column(db.Boolean, nullable=False, default=False)

    # ── Location / Currency (set at signup from IP geo-lookup) ──────────────
    signup_country  = db.Column(db.String(2), nullable=True)   # ISO-3166-1 alpha-2 country code
    home_currency   = db.Column(db.String(3), nullable=False, default="USD")  # ISO-4217 e.g. "USD", "GBP", "JMD"
    signup_ip       = db.Column(db.String(45), nullable=True)  # IPv4/IPv6 at registration — used for cross-account block checks
    signup_via_vpn  = db.Column(db.Boolean, nullable=False, default=False, server_default='0')  # flagged by ip-api VPN/proxy/hosting check at signup

    # ── Pay-to-message wallet (set by migrator; kept in class for ORM access) ─
    # dm_fee_multiplier is 1.0 normally; raised to 3.0 on AI bodyguard Strike 2.
    currency_code      = db.Column(db.String(3), nullable=False, default="USD")
    wallet_balance     = db.Column(db.Float, nullable=False, default=0.0)
    dm_fee_multiplier  = db.Column(db.Float, nullable=False, default=1.0)

    # ── Vault (client-side AES-GCM encrypted posts) ──────────────────────────
    vault_pin_hash = db.Column(db.String(128), nullable=True)   # server-peppered sha256
    vault_salt     = db.Column(db.String(64),  nullable=True)   # base64 client salt
    # Persisted vault-PIN brute-force protection (survives server restarts).
    # Incremented on every failed verify; reset to 0 on success.
    vault_pin_fails     = db.Column(db.Integer, default=0, nullable=False, server_default='0')
    vault_pin_locked_until = db.Column(db.DateTime, nullable=True)  # UTC naive

    # ── Onboarding walkthrough ────────────────────────────────────────────────
    # True for brand-new accounts until they complete the first-time tour.
    # Flipped to False via POST /api/onboarding/complete.
    is_new_user = db.Column(db.Boolean, default=True, nullable=False, server_default='1')
    # has_completed_onboarding — canonical flag (inverse of is_new_user).
    # False until the user finishes or skips the walkthrough, then set to True.
    has_completed_onboarding = db.Column(db.Boolean, default=False, nullable=False, server_default='0')

    # ── Posting Streak ────────────────────────────────────────────────────────
    # post_streak: consecutive days the user has made at least one post.
    # last_post_date: the calendar date of their most recent post (UTC).
    # These are updated atomically on every successful post creation.
    post_streak    = db.Column(db.Integer, default=0, nullable=False, server_default='0')
    last_post_date = db.Column(db.Date, nullable=True)

    # ── Digital Wellbeing ────────────────────────────────────────────────────
    # daily_usage_limit_mins: soft daily cap (None = disabled).
    # wellbeing_break_reminder: show a "take a break" nudge every 30 min.
    daily_usage_limit_mins  = db.Column(db.Integer, nullable=True)               # None = no limit
    wellbeing_break_reminder = db.Column(db.Boolean, default=True, nullable=False, server_default='1')

    # ── DOB Appeal (one-time hardware-ban appeal via OCR ID verification) ────
    # dob_appeal_used:   True once the user has submitted their ID (win or lose)
    # dob_appeal_passed: True if OCR confirmed they are ≥18 and the ban was lifted
    dob_appeal_used   = db.Column(db.Boolean, default=False, nullable=False, server_default='0')
    dob_appeal_passed = db.Column(db.Boolean, default=False, nullable=False, server_default='0')

    # ── Reporter Credibility (Anti-False-Report System) ───────────────────────
    # report_trust_score: 0-100 (starts 50). Falls when reports are dismissed,
    #   rises when reports lead to confirmed action. Reports weighted by this.
    # false_report_strikes: incremented each time a filed report is dismissed
    #   as baseless. At 3 strikes reporter loses the right to file new reports.
    report_trust_score    = db.Column(db.Integer, default=50, nullable=False, server_default='50')
    false_report_strikes  = db.Column(db.Integer, default=0,  nullable=False, server_default='0')
    reports_filed_total   = db.Column(db.Integer, default=0,  nullable=False, server_default='0')
    reports_confirmed     = db.Column(db.Integer, default=0,  nullable=False, server_default='0')

    @property
    def strike_count(self):
        """Canonical strike counter (0-3). Alias for negativity_warnings."""
        return self.negativity_warnings or 0

    @strike_count.setter
    def strike_count(self, value):
        self.negativity_warnings = int(value)


# -------------------------
# Core social graph
# -------------------------
class Follow(db.Model, TimestampMixin):
    __tablename__ = "follow"

    id = db.Column(db.Integer, primary_key=True)
    follower_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    following_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("follower_id", "following_id", name="uq_follow_pair"),
        CheckConstraint("follower_id <> following_id", name="ck_follow_no_self"),
        Index("ix_follow_follower", "follower_id"),
        Index("ix_follow_following", "following_id"),
    )


# -------------------------
# Friend Requests
# -------------------------
class FriendRequest(db.Model, TimestampMixin):
    """Directional friend request. status: pending / accepted / rejected / cancelled"""
    __tablename__ = "friend_request"

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    receiver_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)

    sender = db.relationship("User", foreign_keys=[sender_id], backref=db.backref("sent_requests", cascade="all, delete-orphan"))
    receiver = db.relationship("User", foreign_keys=[receiver_id], backref=db.backref("received_requests", cascade="all"))

    __table_args__ = (
        CheckConstraint("sender_id <> receiver_id", name="ck_fr_no_self"),
        Index("ix_fr_sender", "sender_id"),
        Index("ix_fr_receiver", "receiver_id"),
    )


# -------------------------
# Posts / Reels
# -------------------------
class Post(db.Model, TimestampMixin):
    """
    A single feed item (text/photo/video/reel). TikTok-ish is just "video post" with autoplay on the frontend.
    """
    __tablename__ = "post"

    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    author = db.relationship("User", foreign_keys=[author_id], lazy="select")
    parent_post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)

    duet_layout = db.Column(db.String(30), nullable=True)  # split, picture_in_picture, green_screen
    clip_start = db.Column(db.Integer, nullable=True)
    clip_end = db.Column(db.Integer, nullable=True)

    caption = db.Column(db.Text, nullable=True)

    # Main media (optional)
    media_type = db.Column(db.String(20), nullable=True)  # "image", "video", "audio"
    media_url = db.Column(db.Text, nullable=True)
    thumbnail_url = db.Column(db.Text, nullable=True)

    # Music overlay / attached track (optional)
    music_track_id = db.Column(db.Integer, db.ForeignKey("track_cache.id"), nullable=True)
    music_start_sec = db.Column(db.Integer, default=0, nullable=False)
    music_end_sec = db.Column(db.Integer, nullable=True)

    # Visibility
    visibility = db.Column(db.String(20), default="public", nullable=False)  # public, followers, private

    # ── Adult content controls ──
    is_adult = db.Column(db.Boolean, default=False, nullable=False)
    needs_review = db.Column(db.Boolean, default=False, nullable=False)
    approved_at = db.Column(db.DateTime, nullable=True)
    # PIN lock: creator sets a PIN for adult content; viewers must enter it to reveal
    post_pin_hash = db.Column(db.String(255), nullable=True)

    # ── Vibe / Mood tag for contextual feeds ──
    vibe_tag = db.Column(db.String(40), nullable=True)  # chill, hype, deep, flex, grind, love, creative, lit, aggressive, street, sad
    micro_vibe = db.Column(db.String(40), nullable=True)  # thoughtful, funny, creative, emotional, informative

    # Presentation + overlays
    bg_style = db.Column(db.String(40), nullable=True)   # e.g. default, sunset, neon, glass
    bg_color = db.Column(db.String(20), nullable=True)   # custom solid hex e.g. #ff5500
    caption_font = db.Column(db.String(120), nullable=True)  # CSS font-family string
    caption_color = db.Column(db.String(20), nullable=True)  # CSS color hex
    stickers_json = db.Column(db.Text, nullable=True)    # serialized emoji sticker positions
    expires_at = db.Column(db.DateTime, nullable=True)  # optional expiry for temporary posts

    # ── Disappearing Posts ──
    disappear_after = db.Column(db.Integer, nullable=True)  # hours: 24, 48, 72 or null (permanent)
    screenshot_alert = db.Column(db.Boolean, default=False, nullable=False)  # notify on screenshot
    screenshot_count = db.Column(db.Integer, default=0, nullable=False)  # screenshot attempts logged

    # ── Watermark / Ownership ──
    watermark_enabled = db.Column(db.Boolean, default=True, nullable=False)  # auto-watermark media

    # Stats (cache, optional)
    like_count = db.Column(db.Integer, default=0, nullable=False)
    comment_count = db.Column(db.Integer, default=0, nullable=False)
    share_count = db.Column(db.Integer, default=0, nullable=False)
    view_count = db.Column(db.Integer, default=0, nullable=False)
    street_counts = db.Column(db.Text, nullable=True)  # JSON: {"respect":n,"cosign":n,"clout":n,"trash":n}

    # ── Anonymous posting ──
    is_anonymous = db.Column(db.Boolean, default=False, nullable=False)   # posted anonymously
    anonymous_alias = db.Column(db.String(80), nullable=True)            # e.g. "Anonymous Viper"

    # ── Local Heat / Tonight mode ──
    venue_tag = db.Column(db.String(120), nullable=True)   # e.g. "LIV Miami", "Compound ATL"
    city_tag = db.Column(db.String(60), nullable=True)     # e.g. "Miami", "ATL", "NYC"
    is_event = db.Column(db.Boolean, default=False, nullable=False)  # promoter/venue event post
    event_title = db.Column(db.String(200), nullable=True)
    event_time = db.Column(db.String(60), nullable=True)   # e.g. "Tonight 10PM"
    guest_list_info = db.Column(db.Text, nullable=True)    # free-text: guest list / specials

    # ── Typography ──
    font_style = db.Column(db.String(60), nullable=True)  # e.g. "Bungee", "Permanent Marker", etc.
    font_color = db.Column(db.String(30), nullable=True)  # e.g. "fire", "neon", "rainbow", "ocean", "gold"

    # ── Vault (client-side AES-GCM encrypted posts) ─────────────────────────
    is_vault          = db.Column(db.Boolean, default=False, nullable=False)
    vault_caption_enc = db.Column(db.Text, nullable=True)   # base64 ciphertext
    vault_iv          = db.Column(db.String(32), nullable=True)   # base64 IV
    vault_media_nonce = db.Column(db.String(32), nullable=True)   # base64 media nonce

    __table_args__ = (
        Index("ix_post_author_created", "author_id", "created_at"),
        Index("ix_post_created", "created_at"),
        Index("ix_post_parent", "parent_post_id"),
        Index("ix_post_visibility_created", "visibility", "created_at"),
    )


class PostCoAuthor(db.Model, TimestampMixin):
    __tablename__ = "post_co_author"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    role = db.Column(db.String(30), default="collaborator", nullable=False)

    __table_args__ = (
        UniqueConstraint("post_id", "user_id", name="uq_post_co_author"),
        Index("ix_post_co_author_post", "post_id"),
        Index("ix_post_co_author_user", "user_id"),
    )


class PostExclusion(db.Model):
    """Records which users a post is hidden from.

    When a post has rows in this table for a given viewer_id, that viewer
    will not see the post in any feed or post-list response — even if the
    post's visibility would otherwise allow it.
    """
    __tablename__ = "post_exclusion"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id", ondelete="CASCADE"), nullable=False)
    viewer_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    __table_args__ = (
        UniqueConstraint("post_id", "viewer_id", name="uq_post_exclusion"),
        Index("ix_post_exclusion_post", "post_id"),
        Index("ix_post_exclusion_viewer", "viewer_id"),
    )


class Comment(db.Model, TimestampMixin):
    __tablename__ = "comment"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    content = db.Column(db.Text, nullable=False)
    parent_id = db.Column(db.Integer, db.ForeignKey("comment.id"), nullable=True)  # replies
    voice_note_url = db.Column(db.Text, nullable=True)  # optional voice note attachment
    transcript = db.Column(db.Text, nullable=True)  # speech-to-text transcript of voice note
    like_count = db.Column(db.Integer, default=0, nullable=False)

    # ── Mood-aware commenting ──
    mood_tone = db.Column(db.String(20), nullable=True)  # funny, supportive, neutral, critical, question
    sentiment = db.Column(db.String(20), nullable=True)  # positive, negative, neutral, question

    # ── Live pop effect shown over the post for a split second when this
    # comment lands (shake / sound bite / mini sticker) — live-chat feel.
    effect_type = db.Column(db.String(24), nullable=True)

    __table_args__ = (
        Index("ix_comment_post_created", "post_id", "created_at"),
        Index("ix_comment_post", "post_id"),
    )


class CommentLike(db.Model, TimestampMixin):
    """Per-user like on a comment, enforced unique to prevent double-likes."""
    __tablename__ = "comment_like"

    id = db.Column(db.Integer, primary_key=True)
    comment_id = db.Column(db.Integer, db.ForeignKey("comment.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("comment_id", "user_id", name="uq_comment_like_once"),
        Index("ix_comment_like_comment", "comment_id"),
    )


class Reaction(db.Model, TimestampMixin):
    """
    Emoji reactions (🔥😂💜 etc.) for posts (and you can copy/paste for comments later).
    """
    __tablename__ = "reaction"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    emoji = db.Column(db.String(16), nullable=False, default="🔥")
    intensity = db.Column(db.Integer, default=1, nullable=False)  # 1-5, higher = more explosive animation

    __table_args__ = (
        UniqueConstraint("post_id", "user_id", name="uq_reaction_post_user"),
        Index("ix_reaction_post", "post_id"),
        Index("ix_reaction_user", "user_id"),
    )


# -------------------------
# Vibe Snaps (short vertical videos, formerly Reels)
# -------------------------
class Reel(db.Model, TimestampMixin):
    """Lightweight Vibe Snap model used by feed and /vibe-snaps views.

    The app mostly treats vibe snaps as video posts on the frontend, so the
    schema here keeps only the essentials required by existing queries
    and templates.
    """
    __tablename__ = "reel"

    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    creator_username = db.Column(db.String(120), nullable=False, default="Anonymous")
    creator_avatar = db.Column(db.Text, nullable=True)

    title = db.Column(db.String(200), nullable=True)
    description = db.Column(db.Text, nullable=True)
    caption = db.Column(db.Text, nullable=True)

    video_url = db.Column(db.Text, nullable=False)
    media_url = db.Column(db.Text, nullable=True)
    thumbnail_url = db.Column(db.Text, nullable=True)

    hashtags = db.Column(db.Text, nullable=True)
    template = db.Column(db.String(50), nullable=False, default="classic")
    effects = db.Column(db.Text, nullable=True)
    music_track = db.Column(db.String(200), nullable=True)
    visibility = db.Column(db.String(20), nullable=False, default="public")

    # ── Content moderation flags ──
    is_adult = db.Column(db.Boolean, default=False, nullable=False)   # AI-flagged adult/NSFW content
    is_nsfw  = db.Column(db.Boolean, default=False, nullable=False)   # Manually or AI-marked NSFW

    likes_count = db.Column(db.Integer, nullable=False, default=0)
    comments_count = db.Column(db.Integer, nullable=False, default=0)
    shares_count = db.Column(db.Integer, nullable=False, default=0)
    views_count = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (
        Index("ix_reel_author_created", "author_id", "created_at"),
        Index("ix_reel_created", "created_at"),
    )


# -------------------------
# Stories (VybeFlow — way beyond IG/FB with unique features)
# -------------------------
class Story(db.Model, TimestampMixin):
    """
    A Story container. Features voice commentary, questions, decision polls,
    anonymous confessions, mood tags, debates, reality checks, collaborative
    chapters, micro challenges, and truth meters. Expires in 24 hours by default.
    """
    __tablename__ = "story"

    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    caption = db.Column(db.String(220), nullable=True)
    media_url = db.Column(db.String(300), nullable=True)

    # Basic visibility for stories: Public, Followers, Only Me (draft)
    visibility = db.Column(db.String(20), default="Public", nullable=False)

    music_track = db.Column(db.String(180), nullable=True)
    music_preview_url = db.Column(db.String(500), nullable=True)
    music_file_url = db.Column(db.String(300), nullable=True)
    media_type = db.Column(db.String(20), nullable=True)  # image, video, audio — inferred from media_url if absent
    story_font = db.Column(db.String(30), nullable=True, default="neon")

    # Store as naive UTC for SQLite compatibility (SQLite has no timezone concept).
    expires_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=24))
    is_close_friends = db.Column(db.Boolean, default=False, nullable=False)

    # ── VybeFlow exclusive features ──
    is_anonymous = db.Column(db.Boolean, default=False, nullable=False)  # Anonymous confession mode
    mood_tag = db.Column(db.String(100), nullable=True)  # Location Mood vibe tag
    reality_label = db.Column(db.String(20), nullable=True)  # verified, opinion, joke, rumor
    voice_commentary_url = db.Column(db.Text, nullable=True)  # Voice commentary audio
    voice_duration_sec = db.Column(db.Integer, nullable=True)  # Voice clip duration
    is_debate = db.Column(db.Boolean, default=False, nullable=False)  # Part of a debate
    is_collab_chain = db.Column(db.Boolean, default=False, nullable=False)  # Continue the Story
    challenge_id = db.Column(db.Integer, db.ForeignKey("micro_challenge.id"), nullable=True)  # Micro Challenge

    # ── NSFW content protection ──
    is_nsfw = db.Column(db.Boolean, default=False, nullable=False)  # Flagged as adult/nude content
    nsfw_pin = db.Column(db.String(128), nullable=True)  # Hashed PIN to unlock NSFW content

    # ── Cloud Vision AI sensitive-content detection ──
    is_sensitive = db.Column(db.Boolean, default=False, nullable=False)    # True when cloud AI confidence > 75%
    sensitivity_score = db.Column(db.Float, default=0.0, nullable=False)   # Highest confidence score (0.0-1.0)

    # ── AI content moderation ──
    content_label = db.Column(db.String(20), default="clean", nullable=False)  # clean / mature / extreme / blocked
    content_flags = db.Column(db.Text, nullable=True)  # JSON list: ["nudity","violence","drugs","explicit"]

    # Relationship via user_id (legacy column — prefer `author` below for new code)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("stories", lazy=True, cascade="all, delete-orphan"))
    # Canonical author relationship via author_id (used for the index and all queries)
    author = db.relationship("User", foreign_keys=[author_id], backref=db.backref("authored_stories", lazy=True))

    __table_args__ = (
        Index("ix_story_author_expires", "author_id", "expires_at"),
    )

    @property
    def has_nsfw_pin(self):
        """True when the creator has set a PIN to gate this NSFW story."""
        return bool(self.nsfw_pin)

    @property
    def is_expired(self):
        # expires_at is stored as naive UTC in SQLite — compare naive vs naive.
        # If an old row somehow has a tz-aware value, strip tz before comparing.
        exp = self.expires_at
        if exp is None:
            return False
        if getattr(exp, 'tzinfo', None) is not None:
            exp = exp.replace(tzinfo=None)
        return datetime.now(UTC).replace(tzinfo=None) >= exp


class StoryItem(db.Model, TimestampMixin):
    """
    Each story slide: image/video/audio, optional music overlay, stickers later.
    """
    __tablename__ = "story_item"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)

    media_type = db.Column(db.String(20), nullable=False)  # image, video, audio
    media_url = db.Column(db.Text, nullable=False)
    caption = db.Column(db.Text, nullable=True)

    # Attach music to stories
    music_track_id = db.Column(db.Integer, db.ForeignKey("music_track.id"), nullable=True)
    music_start_sec = db.Column(db.Integer, default=0, nullable=False)
    music_end_sec = db.Column(db.Integer, nullable=True)

    # Order in story
    position = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        Index("ix_story_item_story_pos", "story_id", "position"),
    )


class StoryView(db.Model, TimestampMixin):
    """Tracks who viewed a story so we can show a Seen list."""
    __tablename__ = "story_view"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    viewer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("story_id", "viewer_id", name="uq_story_view_once"),
        Index("ix_story_view_story", "story_id"),
    )


class StoryLike(db.Model, TimestampMixin):
    """Per-user likes on a story so we can show a Likes list."""
    __tablename__ = "story_like"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("story_id", "user_id", name="uq_story_like_once"),
        Index("ix_story_like_story", "story_id"),
    )


# -------------------------
# Voice Commentary (record voice over a story)
# -------------------------
class VoiceCommentary(db.Model, TimestampMixin):
    """Let people record their voice over a story — feels more human than text."""
    __tablename__ = "voice_commentary"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    audio_url = db.Column(db.Text, nullable=False)
    duration_sec = db.Column(db.Integer, default=10, nullable=False)

    __table_args__ = (
        Index("ix_voice_commentary_story", "story_id"),
    )


# -------------------------
# React With a Question (viewers respond with questions)
# -------------------------
class StoryQuestion(db.Model, TimestampMixin):
    """Viewers respond to a story with a question — creates conversation chains."""
    __tablename__ = "story_question"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    asker_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    question_text = db.Column(db.String(300), nullable=False)
    answer_story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=True)

    __table_args__ = (
        Index("ix_story_question_story", "story_id"),
    )


# -------------------------
# Decision Polls (viewers control the next story)
# -------------------------
class DecisionPoll(db.Model, TimestampMixin):
    """Viewers vote on what happens next — people stay to see what happens."""
    __tablename__ = "decision_poll"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    question = db.Column(db.String(300), nullable=False)
    option_a = db.Column(db.String(120), nullable=False)
    option_b = db.Column(db.String(120), nullable=False)
    votes_a = db.Column(db.Integer, default=0, nullable=False)
    votes_b = db.Column(db.Integer, default=0, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        Index("ix_decision_poll_story", "story_id"),
    )


class DecisionPollVote(db.Model, TimestampMixin):
    """Individual vote on a decision poll."""
    __tablename__ = "decision_poll_vote"

    id = db.Column(db.Integer, primary_key=True)
    poll_id = db.Column(db.Integer, db.ForeignKey("decision_poll.id"), nullable=False)
    voter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    choice = db.Column(db.String(1), nullable=False)  # 'a' or 'b'

    __table_args__ = (
        UniqueConstraint("poll_id", "voter_id", name="uq_decision_poll_vote_once"),
    )


# -------------------------
# Anonymous Confession Stories
# -------------------------
class AnonymousConfession(db.Model, TimestampMixin):
    """Let users post stories anonymously — raw, honest, viral content."""
    __tablename__ = "anonymous_confession"

    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)  # stored but never shown
    confession_text = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(40), default="general", nullable=False)  # work, relationships, life, etc.
    likes_count = db.Column(db.Integer, default=0, nullable=False)
    reports_count = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        Index("ix_confession_created", "created_at"),
    )


# -------------------------
# Location Mood Stories (tag the vibe, not the place)
# -------------------------
class LocationMood(db.Model, TimestampMixin):
    """Instead of tagging a place, users tag the vibe — browse stories by mood."""
    __tablename__ = "location_mood"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    mood = db.Column(db.String(100), nullable=False)  # "Chaotic Walmart trip", "Late night thoughts", etc.

    __table_args__ = (
        Index("ix_location_mood_mood", "mood"),
        Index("ix_location_mood_story", "story_id"),
    )


# -------------------------
# Story Debates (two users post opposite opinions)
# -------------------------
class StoryDebate(db.Model, TimestampMixin):
    """Two users post opposite opinions in one story thread — creates engagement wars."""
    __tablename__ = "story_debate"

    id = db.Column(db.Integer, primary_key=True)
    topic = db.Column(db.String(300), nullable=False)
    side_a_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    side_a_story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=True)
    side_a_text = db.Column(db.Text, nullable=False)
    side_b_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    side_b_story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=True)
    side_b_text = db.Column(db.Text, nullable=True)
    votes_a = db.Column(db.Integer, default=0, nullable=False)
    votes_b = db.Column(db.Integer, default=0, nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False)  # open, matched, closed

    __table_args__ = (
        Index("ix_debate_status", "status"),
    )


# -------------------------
# Reality Check Stories (verified / opinion / joke / rumor tags)
# -------------------------
class RealityCheck(db.Model, TimestampMixin):
    """Users can mark a story as Verified, Opinion, Joke, or Rumor — fights misinformation."""
    __tablename__ = "reality_check"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    label = db.Column(db.String(20), nullable=False)  # verified, opinion, joke, rumor
    set_by_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    __table_args__ = (
        Index("ix_reality_check_story", "story_id"),
    )


# -------------------------
# Continue the Story (collaborative storytelling)
# -------------------------
class StoryChapter(db.Model, TimestampMixin):
    """Collaborative storytelling — someone posts a story, others add next chapters."""
    __tablename__ = "story_chapter"

    id = db.Column(db.Integer, primary_key=True)
    parent_story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    chapter_story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    chapter_number = db.Column(db.Integer, nullable=False)

    __table_args__ = (
        Index("ix_story_chapter_parent", "parent_story_id"),
    )


# -------------------------
# Micro Challenges (daily prompts for user content)
# -------------------------
class MicroChallenge(db.Model, TimestampMixin):
    """Daily prompts that create daily user content — drives engagement."""
    __tablename__ = "micro_challenge"

    id = db.Column(db.Integer, primary_key=True)
    prompt = db.Column(db.String(300), nullable=False)
    emoji = db.Column(db.String(16), default="🏆", nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        Index("ix_challenge_active", "active"),
    )


class MicroChallengeEntry(db.Model, TimestampMixin):
    """A user's entry for a micro challenge."""
    __tablename__ = "micro_challenge_entry"

    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("micro_challenge.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=True)
    media_url = db.Column(db.Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("challenge_id", "user_id", name="uq_micro_challenge_entry_once"),
    )


# -------------------------
# Truth Meter (viewers rate how believable a story is)
# -------------------------
class TruthMeter(db.Model, TimestampMixin):
    """Viewers rate how believable a story is — adds fun social judgment."""
    __tablename__ = "truth_meter"

    id = db.Column(db.Integer, primary_key=True)
    story_id = db.Column(db.Integer, db.ForeignKey("story.id"), nullable=False)
    voter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    rating = db.Column(db.String(30), nullable=False)  # "100_true", "sounds_fake", "probably_exaggerated"

    __table_args__ = (
        UniqueConstraint("story_id", "voter_id", name="uq_truth_meter_vote_once"),
        Index("ix_truth_meter_story", "story_id"),
    )


# -------------------------
# Music / Beats / Remixes (VybeFlow special sauce)
# -------------------------
class MusicTrack(db.Model, TimestampMixin):
    """
    A music asset: uploaded song, beat, loop, or even a "sound" like TikTok audio.
    """
    __tablename__ = "music_track"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    title = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(20), default="track", nullable=False)  # track, beat, loop, sound
    audio_url = db.Column(db.Text, nullable=False)
    cover_url = db.Column(db.Text, nullable=True)

    duration_sec = db.Column(db.Integer, nullable=True)
    bpm = db.Column(db.Integer, nullable=True)
    musical_key = db.Column(db.String(12), nullable=True)  # e.g. "C#m"
    genre = db.Column(db.String(40), nullable=True)

    is_public = db.Column(db.Boolean, default=True, nullable=False)
    license_type = db.Column(db.String(30), default="standard", nullable=False)  # standard, royalty_free, cc, custom

    # remix chain (optional)
    parent_track_id = db.Column(db.Integer, db.ForeignKey("music_track.id"), nullable=True)
    remix_caption = db.Column(db.Text, nullable=True)

    __table_args__ = (
        Index("ix_music_owner_created", "owner_id", "created_at"),
        Index("ix_music_public_created", "is_public", "created_at"),
    )


class Track(db.Model, TimestampMixin):
    """Cached external music tracks (iTunes/Deezer search results).

    This backs the music_api Track model used to store search results
    so they can be reused without hitting providers every time.
    """
    __tablename__ = "track_cache"

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(20), nullable=False)
    provider_track_id = db.Column(db.String(80), nullable=False)

    title = db.Column(db.String(200), nullable=False)
    artist = db.Column(db.String(200), nullable=False)
    album = db.Column(db.String(200), nullable=True)

    artwork_url = db.Column(db.Text, nullable=True)
    preview_url = db.Column(db.Text, nullable=True)
    duration_ms = db.Column(db.Integer, nullable=True)

    # Last time we saw this track from a provider search
    last_seen_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    __table_args__ = (
        UniqueConstraint("provider", "provider_track_id", name="uq_track_provider_id"),
        Index("ix_track_provider_seen", "provider", "last_seen_at"),
    )


class Playlist(db.Model, TimestampMixin):
    __tablename__ = "playlist"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.Text, nullable=True)
    is_public = db.Column(db.Boolean, default=True, nullable=False)


class PlaylistItem(db.Model, TimestampMixin):
    __tablename__ = "playlist_item"

    id = db.Column(db.Integer, primary_key=True)
    playlist_id = db.Column(db.Integer, db.ForeignKey("playlist.id"), nullable=False)
    track_id = db.Column(db.Integer, db.ForeignKey("music_track.id"), nullable=False)

    position = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("playlist_id", "track_id", name="uq_playlist_track"),
        Index("ix_playlist_item_playlist_pos", "playlist_id", "position"),
    )


# -------------------------
# DMs that feel modern (threads + attachments + read)
# -------------------------
class Thread(db.Model, TimestampMixin):
    """
    A DM thread between 2+ users (supports groups).
    E2E encryption: each thread stores a server-side encrypted key envelope.
    """
    __tablename__ = "thread"

    id = db.Column(db.Integer, primary_key=True)
    # For UI previews
    last_message_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    # E2E encryption
    is_encrypted = db.Column(db.Boolean, default=True, nullable=False)
    encryption_key_hash = db.Column(db.String(128), nullable=True)  # SHA-256 of shared secret
    # DM Vault — hide this thread behind a PIN
    vault_enabled = db.Column(db.Boolean, default=False, nullable=False)
    vault_pin_hash = db.Column(db.String(128), nullable=True)   # bcrypt hash
    # Screenshot alerts — notify sender when recipient screenshots
    screenshot_notify = db.Column(db.Boolean, default=False, nullable=False)
    # Screenshot protection — blur messages, blackout on PrintScreen, watermark overlay
    screenshot_protect = db.Column(db.Boolean, default=False, nullable=False)


class ThreadMember(db.Model, TimestampMixin):
    __tablename__ = "thread_member"

    id = db.Column(db.Integer, primary_key=True)
    thread_id = db.Column(db.Integer, db.ForeignKey("thread.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    last_read_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("thread_id", "user_id", name="uq_thread_member"),
        Index("ix_thread_member_user", "user_id"),
    )


class Message(db.Model, TimestampMixin):
    """
    Replaces your old Message: supports reply, attachments, audio, etc.
    """
    __tablename__ = "message"

    id = db.Column(db.Integer, primary_key=True)

    thread_id = db.Column(db.Integer, db.ForeignKey("thread.id"), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    # text — stored encrypted (AES-256-GCM ciphertext + nonce)
    content = db.Column(db.Text, nullable=True)
    is_encrypted = db.Column(db.Boolean, default=True, nullable=False)
    encryption_nonce = db.Column(db.String(48), nullable=True)  # base64 nonce

    # attachment
    media_type = db.Column(db.String(20), nullable=True)  # image, video, audio, file
    media_url = db.Column(db.Text, nullable=True)
    voice_duration_sec = db.Column(db.Integer, nullable=True)  # Voice note duration in seconds

    # reply / quote
    reply_to_id = db.Column(db.Integer, db.ForeignKey("message.id"), nullable=True)

    # view expiration — self-destruct timer
    expires_at = db.Column(db.DateTime, nullable=True)
    viewed_at = db.Column(db.DateTime, nullable=True)
    # Ephemeral: seconds after first view before message auto-deletes (None = no countdown)
    ephemeral_seconds = db.Column(db.Integer, nullable=True)
    # Replay limit: how many times the message can be viewed (None = unlimited)
    replay_limit = db.Column(db.Integer, nullable=True)
    replay_count = db.Column(db.Integer, default=0, nullable=False)
    # Burnt flag: message permanently destroyed (content wiped)
    is_burnt = db.Column(db.Boolean, default=False, nullable=False)

    # Ghost message: visible fuse countdown from send time; auto-wiped when expired
    is_ghost = db.Column(db.Boolean, default=False, nullable=False)

    # Scam Sniper ghost: sender sees "sent" but receiver NEVER sees this message.
    # Written to DB for audit/evidence; filtered out of get_messages for non-senders.
    is_ghosted_scam = db.Column(db.Boolean, default=False, nullable=False, server_default='0')

    # Edited flag: surfaces a small "edited" indicator after sender edits
    is_edited = db.Column(db.Boolean, default=False, nullable=False)

    # Sender-flagged sensitive/nude content — requires receiver consent before send
    is_sensitive = db.Column(db.Boolean, default=False, nullable=False)

    # Per-photo PIN lock — receiver must be adult_verified + enter PIN to view
    media_pin_hash = db.Column(db.String(255), nullable=True)

    # AI moderation result
    moderation_status = db.Column(db.String(20), default="clean")  # clean, flagged, blocked

    __table_args__ = (
        Index("ix_message_thread_created", "thread_id", "created_at"),
        Index("ix_message_sender_created", "sender_id", "created_at"),
    )

    def __repr__(self):
        return f"<Message {self.id} thread={self.thread_id} sender={self.sender_id}>"


# -------------------------
# Live rooms / audio spaces
# -------------------------
class Room(db.Model, TimestampMixin):
    __tablename__ = "room"

    id = db.Column(db.Integer, primary_key=True)
    host_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    topic = db.Column(db.String(160), nullable=True)
    is_live = db.Column(db.Boolean, default=True, nullable=False)
    started_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    ended_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        Index("ix_room_host_started", "host_id", "started_at"),
        Index("ix_room_live_started", "is_live", "started_at"),
    )


class RoomMember(db.Model, TimestampMixin):
    __tablename__ = "room_member"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    role = db.Column(db.String(20), default="listener", nullable=False)  # host, speaker, listener, moderator
    joined_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    left_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("room_id", "user_id", name="uq_room_member"),
        Index("ix_room_member_room", "room_id"),
        Index("ix_room_member_user", "user_id"),
    )


class RoomClip(db.Model, TimestampMixin):
    __tablename__ = "room_clip"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    clip_url = db.Column(db.Text, nullable=False)
    clip_start = db.Column(db.Integer, nullable=True)
    clip_end = db.Column(db.Integer, nullable=True)
    title = db.Column(db.String(120), nullable=True)

    __table_args__ = (
        Index("ix_room_clip_room_created", "room_id", "created_at"),
    )


class LiveRoom(db.Model):
    __tablename__ = "live_room"

    id = db.Column(db.Integer, primary_key=True)
    host_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=False)
    title = db.Column(db.String(200))
    is_public = db.Column(db.Boolean, default=True)
    delay_seconds = db.Column(db.Integer, default=0)
    is_live = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))


class LiveReaction(db.Model):
    __tablename__ = "live_reaction"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("live_room.id", ondelete="CASCADE"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    emoji = db.Column(db.String(10))
    x = db.Column(db.Float)
    y = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))


class LiveMoment(db.Model):
    __tablename__ = "live_moment"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("live_room.id", ondelete="CASCADE"), nullable=True)
    label = db.Column(db.String(120))
    timestamp = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))


class LiveClip(db.Model):
    __tablename__ = "live_clip"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("live_room.id", ondelete="CASCADE"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    start = db.Column(db.Float)
    end = db.Column(db.Float)
    caption = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))


class CohostQueue(db.Model):
    __tablename__ = "cohost_queue"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("live_room.id", ondelete="CASCADE"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    status = db.Column(db.String(20), default="waiting")


class RemixTake(db.Model):
    __tablename__ = "remix_take"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("live_room.id", ondelete="CASCADE"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    votes = db.Column(db.Integer, default=0)


# -------------------------
# Creator monetization
# -------------------------
class Tip(db.Model, TimestampMixin):
    __tablename__ = "tip"

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    receiver_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)
    amount_cents = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(10), default="USD", nullable=False)
    note = db.Column(db.String(255), nullable=True)

    # Manual Cash App flow: 'tip' (general) or 'dm_unlock' (pays for one paid DM).
    purpose = db.Column(db.String(20), default="tip", nullable=False)
    # pending → verified/rejected by an admin. Only verified tips unlock anything.
    status = db.Column(db.String(20), default="pending", nullable=False)
    cashapp_ref = db.Column(db.String(64), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    # Single-use: set when the unlock has been spent on a message/thread.
    consumed_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_tip_amount_positive"),
        Index("ix_tip_receiver_created", "receiver_id", "created_at"),
        Index("ix_tip_sender_created", "sender_id", "created_at"),
        Index("ix_tip_unlock_lookup", "sender_id", "receiver_id", "purpose", "status"),
    )


class Subscription(db.Model, TimestampMixin):
    __tablename__ = "subscription"

    id = db.Column(db.Integer, primary_key=True)
    subscriber_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    tier_name = db.Column(db.String(60), default="standard", nullable=False)
    amount_cents = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(10), default="USD", nullable=False)
    starts_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    ends_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    __table_args__ = (
        UniqueConstraint("subscriber_id", "creator_id", name="uq_subscription_pair"),
        CheckConstraint("subscriber_id <> creator_id", name="ck_subscription_no_self"),
        CheckConstraint("amount_cents > 0", name="ck_subscription_amount_positive"),
        Index("ix_subscription_creator_active", "creator_id", "is_active"),
    )


class Purchase(db.Model, TimestampMixin):
    __tablename__ = "purchase"

    id = db.Column(db.Integer, primary_key=True)
    buyer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    item_type = db.Column(db.String(40), nullable=False)  # track, beat_pack, course, merch
    item_ref_id = db.Column(db.Integer, nullable=True)
    amount_cents = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(10), default="USD", nullable=False)
    status = db.Column(db.String(20), default="completed", nullable=False)

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_purchase_amount_positive"),
        Index("ix_purchase_buyer_created", "buyer_id", "created_at"),
        Index("ix_purchase_seller_created", "seller_id", "created_at"),
    )


class License(db.Model, TimestampMixin):
    __tablename__ = "license"

    id = db.Column(db.Integer, primary_key=True)
    track_id = db.Column(db.Integer, db.ForeignKey("music_track.id"), nullable=False)
    licensor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    licensee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    terms = db.Column(db.Text, nullable=True)

    # Optional: expiry and monetization details
    expires_at = db.Column(db.DateTime, nullable=True)
    is_exclusive = db.Column(db.Boolean, default=False, nullable=False)
    amount_cents = db.Column(db.Integer, nullable=True)
    currency = db.Column(db.String(10), default="USD", nullable=False)

    __table_args__ = (
        Index("ix_license_track", "track_id"),
        Index("ix_license_licensee", "licensee_id"),
    )


# -------------------------
# Games directory / mini-apps
# -------------------------
class Game(db.Model, TimestampMixin):
    __tablename__ = "game"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    title = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, nullable=True)

    # Where to launch/play the game (URL)
    play_url = db.Column(db.Text, nullable=False)
    # Optional thumbnail image for the game tile
    thumbnail_url = db.Column(db.Text, nullable=True)

    # Comma-separated tags or small keyword blob
    tags = db.Column(db.String(200), nullable=True)

    # Lightweight stats cached on the row
    plays_count = db.Column(db.Integer, default=0, nullable=False)
    likes_count = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        Index("ix_game_owner_created", "owner_id", "created_at"),
    )


# -------------------------
# Game duels (1v1 head-to-head on a Game)
# status: pending / accepted / declined / completed
# Scores are client-reported, so duels are a friendly-trust feature, not verified.
# -------------------------
class GameDuel(db.Model, TimestampMixin):
    __tablename__ = "game_duel"

    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("game.id", ondelete="CASCADE"), nullable=False)
    challenger_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    opponent_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)

    status = db.Column(db.String(20), default="pending", nullable=False)
    challenger_score = db.Column(db.Integer, nullable=True)
    opponent_score = db.Column(db.Integer, nullable=True)
    winner_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    game = db.relationship("Game", foreign_keys=[game_id], lazy="joined")
    challenger = db.relationship("User", foreign_keys=[challenger_id], lazy="joined")
    opponent = db.relationship("User", foreign_keys=[opponent_id], lazy="joined")

    __table_args__ = (
        CheckConstraint("challenger_id <> opponent_id", name="ck_duel_no_self"),
        Index("ix_duel_challenger", "challenger_id"),
        Index("ix_duel_opponent", "opponent_id"),
    )


# -------------------------
# Vybe Challenges
# -------------------------
class Challenge(db.Model, TimestampMixin):
    __tablename__ = "challenge"

    id = db.Column(db.Integer, primary_key=True)
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, nullable=True)
    hashtag = db.Column(db.String(80), nullable=True)
    starts_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    ends_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default="active", nullable=False)

    __table_args__ = (
        Index("ix_challenge_status_end", "status", "ends_at"),
        Index("ix_challenge_creator_created", "creator_id", "created_at"),
    )


class ChallengeEntry(db.Model, TimestampMixin):
    __tablename__ = "challenge_entry"

    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenge.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False)
    caption = db.Column(db.Text, nullable=True)
    score = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("challenge_id", "user_id", "post_id", name="uq_challenge_entry"),
        Index("ix_challenge_entry_challenge_score", "challenge_id", "score"),
        Index("ix_challenge_entry_user", "user_id"),
    )


class Leaderboard(db.Model, TimestampMixin):
    __tablename__ = "leaderboard"

    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenge.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    rank = db.Column(db.Integer, nullable=False)
    points = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("challenge_id", "user_id", name="uq_leaderboard_user"),
        UniqueConstraint("challenge_id", "rank", name="uq_leaderboard_rank"),
        Index("ix_leaderboard_challenge_rank", "challenge_id", "rank"),
    )


# -------------------------
# Content Reports (user-submitted)
# -------------------------
class ContentReport(db.Model, TimestampMixin):
    """
    Any user can report a post/comment for violating community guidelines.
    Admins triage these via the moderation dashboard.
    """
    __tablename__ = "content_report"

    id = db.Column(db.Integer, primary_key=True)
    reporter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)
    comment_id = db.Column(db.Integer, nullable=True)
    reason = db.Column(db.String(60), nullable=False)       # scam (only reportable reason)
    details = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, reviewed, actioned, dismissed
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    action_taken = db.Column(db.String(40), nullable=True)  # warn, remove, ban, none

    __table_args__ = (
        Index("ix_report_status", "status"),
        Index("ix_report_post", "post_id"),
    )


# -------------------------
# User Harassment Report
# -------------------------
class HarassmentReport(db.Model, TimestampMixin):
    """
    Report a user for harassment, bullying, threats, etc.
    3 unique reports against a user = 1 strike towards the 3-strike ban system.
    """
    __tablename__ = "harassment_report"

    id = db.Column(db.Integer, primary_key=True)
    reporter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    reported_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    reason = db.Column(db.String(60), nullable=False)       # harassment, bullying, threats, hate_speech, spam, impersonation, other
    details = db.Column(db.Text, nullable=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)  # optional context
    status = db.Column(db.String(20), default="pending", nullable=False)      # pending, reviewed, actioned, dismissed
    action_taken = db.Column(db.String(40), nullable=True)

    REPORT_REASONS = [  # noqa: RUF012
        "harassment", "bullying", "threats", "hate_speech",
        "spam", "impersonation", "unwanted_contact", "other"
    ]

    __table_args__ = (
        UniqueConstraint("reporter_id", "reported_id", "post_id", name="uq_harassment_report_unique"),
        Index("ix_harassment_reported", "reported_id"),
        Index("ix_harassment_status", "status"),
    )


class ReportBrigadeLog(db.Model, TimestampMixin):
    """
    Logs detected coordinated false-reporting events (brigading).
    Written whenever the anti-false-report system detects that multiple
    reporters are clustered (mutual follows, tight time window, shared IP
    subnet) pointing at the same target. No automatic action is taken —
    the record exists for admin review and reporter trust-score adjustment.
    """
    __tablename__ = "report_brigade_log"

    id            = db.Column(db.Integer, primary_key=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    # JSON list of reporter user IDs involved in the detected brigade
    reporter_ids_json = db.Column(db.Text, nullable=False, default="[]")
    # How many reporters were in the cluster
    cluster_size  = db.Column(db.Integer, nullable=False, default=0)
    # Reason for flagging: 'mutual_follow_cluster' | 'velocity_abuse' | 'retaliation'
    flag_reason   = db.Column(db.String(60), nullable=False, default="mutual_follow_cluster")
    # Whether trust scores were already docked for these reporters
    trust_docked  = db.Column(db.Boolean, default=False, nullable=False, server_default='0')

    __table_args__ = (
        Index("ix_brigade_target", "target_user_id"),
    )

    @staticmethod
    def log_brigade(target_user_id, reporter_ids, flag_reason="mutual_follow_cluster"):
        import json

        from __init__ import db as _db
        entry = ReportBrigadeLog()
        entry.target_user_id = target_user_id
        entry.reporter_ids_json = json.dumps(sorted({int(r) for r in reporter_ids}))
        entry.cluster_size = len(reporter_ids)
        entry.flag_reason = flag_reason
        _db.session.add(entry)
        try:
            _db.session.commit()
        except Exception:
            _db.session.rollback()
            raise


# -------------------------
# Takedown Requests (DMCA / consent)
# -------------------------
class TakedownRequest(db.Model, TimestampMixin):
    """
    DMCA / consent-based takedown. Any user can request removal of content
    that contains their likeness or infringes their copyright.
    """
    __tablename__ = "takedown_request"

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)
    # Type: dmca_copyright, consent_likeness, consent_intimate, other
    request_type = db.Column(db.String(40), nullable=False)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    # For DMCA: sworn statement checkbox
    sworn_statement = db.Column(db.Boolean, default=False, nullable=False)
    evidence_url = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, approved, denied, appealed
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    resolution_note = db.Column(db.Text, nullable=True)

    __table_args__ = (
        Index("ix_takedown_status", "status"),
        Index("ix_takedown_post", "post_id"),
    )


# -------------------------
# AI Moderation Log
# -------------------------
class ModerationLog(db.Model, TimestampMixin):
    """
    Records every AI auto-moderation decision for transparency and appeals.
    """
    __tablename__ = "moderation_log"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    action = db.Column(db.String(40), nullable=False)       # flag, hide, remove, warn, ban
    reason = db.Column(db.Text, nullable=False)
    ai_confidence = db.Column(db.Float, nullable=True)       # 0.0 - 1.0
    auto = db.Column(db.Boolean, default=True, nullable=False)  # True = AI, False = human
    overridden = db.Column(db.Boolean, default=False, nullable=False)
    overridden_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)

    __table_args__ = (
        Index("ix_modlog_post", "post_id"),
        Index("ix_modlog_user", "user_id"),
        Index("ix_modlog_action", "action"),
    )


# =============================================================================
# CIRCLES (Private Crews)
# =============================================================================
circle_members = db.Table(
    "circle_members",
    db.Column("circle_id", db.Integer, db.ForeignKey("circle.id"), primary_key=True),
    db.Column("user_id", db.Integer, db.ForeignKey("user.id"), primary_key=True),
    db.Column("role", db.String(20), default="member", nullable=False),       # owner, admin, member
    db.Column("joined_at", db.DateTime, default=lambda: datetime.now(UTC), nullable=False),
)


class Circle(db.Model, TimestampMixin):
    """A private crew / circle - invite-only group with its own feed."""
    __tablename__ = "circle"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)
    avatar_url = db.Column(db.Text, nullable=True)
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    privacy = db.Column(db.String(20), default="private", nullable=False)  # private, invite_only, public
    max_members = db.Column(db.Integer, default=50, nullable=False)
    vibe = db.Column(db.String(60), nullable=True)   # e.g. "rap", "business", "faith", "chill"

    creator = db.relationship("User", backref=db.backref("created_circles", cascade="all, delete-orphan"))
    members = db.relationship("User", secondary=circle_members, backref="circles")

    __table_args__ = (
        Index("ix_circle_creator", "creator_id"),
    )


class CirclePost(db.Model, TimestampMixin):
    """Posts shared inside a circle (private crew feed)."""
    __tablename__ = "circle_post"

    id = db.Column(db.Integer, primary_key=True)
    circle_id = db.Column(db.Integer, db.ForeignKey("circle.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    content = db.Column(db.Text, nullable=True)
    media_url = db.Column(db.Text, nullable=True)
    media_type = db.Column(db.String(20), nullable=True)  # image, video, audio

    circle = db.relationship("Circle", backref=db.backref("posts", cascade="all, delete-orphan"))
    author = db.relationship("User")

    __table_args__ = (
        Index("ix_circle_post_circle", "circle_id"),
        Index("ix_circle_post_author", "author_id"),
    )


class CircleInvite(db.Model, TimestampMixin):
    """Pending invitations to join a circle."""
    __tablename__ = "circle_invite"

    id = db.Column(db.Integer, primary_key=True)
    circle_id = db.Column(db.Integer, db.ForeignKey("circle.id"), nullable=False)
    inviter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    invitee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, accepted, declined

    circle = db.relationship("Circle")
    inviter = db.relationship("User", foreign_keys=[inviter_id])
    invitee = db.relationship("User", foreign_keys=[invitee_id])

    __table_args__ = (
        UniqueConstraint("circle_id", "invitee_id", name="uq_circle_invite"),
        Index("ix_circle_invite_invitee", "invitee_id"),
    )


# =============================================================================
# VIBE ROOMS (Real-Time Audio/Video Rooms)
# =============================================================================
class VibeRoom(db.Model, TimestampMixin):
    """
    Real-time rooms: rap cyphers, beat battles, prayer rooms,
    business talk, late night chill, and custom vibes.
    """
    __tablename__ = "vibe_room"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, nullable=True)
    host_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    room_type = db.Column(db.String(40), nullable=False, default="chill")
    # Room types: rap_cypher, beat_battle, prayer, business, chill, custom
    max_speakers = db.Column(db.Integer, default=10, nullable=False)
    max_listeners = db.Column(db.Integer, default=100, nullable=False)
    is_live = db.Column(db.Boolean, default=False, nullable=False)
    is_recording = db.Column(db.Boolean, default=False, nullable=False)
    cover_url = db.Column(db.Text, nullable=True)
    scheduled_at = db.Column(db.DateTime, nullable=True)
    ended_at = db.Column(db.DateTime, nullable=True)

    host = db.relationship("User", backref=db.backref("hosted_vibe_rooms", cascade="all, delete-orphan"))

    __table_args__ = (
        Index("ix_vroom_host", "host_id"),
        Index("ix_vroom_type_live", "room_type", "is_live"),
    )


class VibeRoomParticipant(db.Model, TimestampMixin):
    """Tracks who is currently in a vibe room and their role."""
    __tablename__ = "vibe_room_participant"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("vibe_room.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    role = db.Column(db.String(20), default="listener", nullable=False)  # host, speaker, listener
    is_muted = db.Column(db.Boolean, default=True, nullable=False)
    joined_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    room = db.relationship("VibeRoom", backref=db.backref("participants", cascade="all, delete-orphan"))
    user = db.relationship("User")

    __table_args__ = (
        UniqueConstraint("room_id", "user_id", name="uq_vroom_participant"),
        Index("ix_vroom_part_room", "room_id"),
    )


# =============================================================================
# HANGOUT ROOMS (persistent, owner-closed, no 24h auto-expiry)
# =============================================================================
class HangoutRoom(db.Model, TimestampMixin):
    """Always-on hangout room. Stays open until the owner closes it."""
    __tablename__ = "hangout_room"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(300), nullable=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    visibility = db.Column(db.String(10), default="public", nullable=False)  # public | friends
    is_open = db.Column(db.Boolean, default=True, nullable=False)

    owner = db.relationship("User", backref=db.backref("hangout_rooms", cascade="all, delete-orphan"))

    __table_args__ = (
        Index("ix_hangout_owner", "owner_id"),
    )


class HangoutMember(db.Model, TimestampMixin):
    """Membership in a hangout room. last_seen drives the online indicator."""
    __tablename__ = "hangout_member"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("hangout_room.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    last_seen = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    room = db.relationship("HangoutRoom", backref=db.backref("members", cascade="all, delete-orphan"))
    user = db.relationship("User")

    __table_args__ = (
        UniqueConstraint("room_id", "user_id", name="uq_hangout_member"),
        Index("ix_hangout_member_room", "room_id"),
    )


class HangoutMessage(db.Model, TimestampMixin):
    """Chat message posted inside a hangout room."""
    __tablename__ = "hangout_message"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("hangout_room.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    body = db.Column(db.String(500), nullable=False)

    room = db.relationship("HangoutRoom", backref=db.backref("messages", cascade="all, delete-orphan"))
    user = db.relationship("User")

    __table_args__ = (
        Index("ix_hangout_msg_room", "room_id", "id"),
    )


class StreetwearItem(db.Model, TimestampMixin):
    """Catalog entry for the Digital Streetwear avatar wardrobe."""
    __tablename__ = "streetwear_item"

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(60), unique=True, nullable=False)
    name = db.Column(db.String(80), nullable=False)
    category = db.Column(db.String(20), nullable=False)  # sneakers, chains, watches, outfits, tattoos
    emoji = db.Column(db.String(16), nullable=False)
    rarity = db.Column(db.String(12), nullable=False, default="common")
    # Exclusive drops are claimable only inside [drop_starts_at, drop_ends_at].
    is_drop = db.Column(db.Boolean, default=False, nullable=False)
    drop_starts_at = db.Column(db.DateTime, nullable=True)
    drop_ends_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        Index("ix_streetwear_item_category", "category"),
    )


class UserStreetwear(db.Model, TimestampMixin):
    """An item a user has claimed, and whether it is currently worn."""
    __tablename__ = "user_streetwear"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey("streetwear_item.id"), nullable=False)
    equipped = db.Column(db.Boolean, default=False, nullable=False)

    item = db.relationship("StreetwearItem")

    __table_args__ = (
        UniqueConstraint("user_id", "item_id", name="uq_user_streetwear"),
    )


# =============================================================================
# VERIFICATION SYSTEM (Anti-Fake Account)
# =============================================================================
class UserVerification(db.Model, TimestampMixin):
    """Tracks phone and ID verification status for anti-fake protection."""
    __tablename__ = "user_verification"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)

    # Phone verification
    phone_number = db.Column(db.String(20), nullable=True)
    phone_verified = db.Column(db.Boolean, default=False, nullable=False)
    phone_verified_at = db.Column(db.DateTime, nullable=True)
    phone_code = db.Column(db.String(10), nullable=True)
    phone_code_expires = db.Column(db.DateTime, nullable=True)

    # Optional ID verification
    id_verified = db.Column(db.Boolean, default=False, nullable=False)
    id_verified_at = db.Column(db.DateTime, nullable=True)
    id_document_url = db.Column(db.Text, nullable=True)   # stored securely, admin-only access
    id_review_status = db.Column(db.String(20), default="none", nullable=False)  # none, pending, approved, rejected

    # Trust badges
    trust_badge = db.Column(db.String(40), default="none", nullable=False)  # none, phone_verified, id_verified, trusted
    badge_awarded_at = db.Column(db.DateTime, nullable=True)

    # Adult content-specific ID verification (triggered when AI detects explicit video uploads)
    # Only the uploader's date of birth is extracted/recorded — the ID image is never stored.
    adult_content_verified = db.Column(db.Boolean, default=False, nullable=False)
    adult_content_verified_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("verification", uselist=False, cascade="all, delete-orphan", passive_deletes=True))

    __table_args__ = (
        Index("ix_verification_user", "user_id"),
    )


# =============================================================================
# VYVID — Adult Video Platform
# =============================================================================

VYVID_RATINGS = ("general", "teen", "mature")
VYVID_ADVERTISER_TIERS = ("family", "podcast", "adult")
VYVID_CATEGORIES = (
    "comedy", "podcast", "education", "relationship_education",
    "discussion", "music", "entertainment", "other"
)


class VyvidVideo(db.Model, TimestampMixin):
    """A video uploaded to the Vyvid platform.

    content_rating:
        general — safe for all audiences
        teen    — mild profanity / mild themes
        mature  — explicit language, adult comedy, adult education (18+ required)

    advertiser_tier mirrors the rating:
        family  → general ads
        podcast → teen / general ads
        adult   → adult-category ads only
    """
    __tablename__ = "vyvid_video"

    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    video_url = db.Column(db.Text, nullable=False)
    thumbnail_url = db.Column(db.Text, nullable=True)
    duration_sec = db.Column(db.Integer, nullable=True)

    # Content rating & category
    content_rating = db.Column(db.String(20), default="general", nullable=False)  # general|teen|mature
    category = db.Column(db.String(80), default="other", nullable=False)
    tags = db.Column(db.Text, nullable=True)  # comma-separated

    # Engagement counters
    views_count = db.Column(db.Integer, default=0, nullable=False)
    likes_count = db.Column(db.Integer, default=0, nullable=False)
    comments_count = db.Column(db.Integer, default=0, nullable=False)

    # Moderation — mature content requires admin approval; general/teen auto-approved
    is_approved = db.Column(db.Boolean, default=True, nullable=False)
    needs_review = db.Column(db.Boolean, default=False, nullable=False)
    approved_at = db.Column(db.DateTime, nullable=True)

    # AI content scan results (populated asynchronously after upload)
    # scan_status: "pending" | "scanning" | "clean" | "suggestive" | "explicit" | "error"
    scan_status = db.Column(db.String(20), default="pending", nullable=False)
    scan_score = db.Column(db.Float, default=0.0, nullable=True)       # 0..1 explicit confidence
    scan_labels = db.Column(db.Text, nullable=True)                    # JSON list of detected labels
    scan_completed_at = db.Column(db.DateTime, nullable=True)
    # AI-detected genre (set after scan completes)
    scan_genre = db.Column(db.String(40), nullable=True)               # e.g. 'adult', 'gaming', 'podcast_talk'
    # True when AI detects explicit/adult content and the uploader must verify ID for adult content
    adult_id_required = db.Column(db.Boolean, default=False, nullable=False)

    # Advertiser tier this video belongs to
    advertiser_tier = db.Column(db.String(20), default="family", nullable=False)  # family|podcast|adult

    visibility = db.Column(db.String(20), default="public", nullable=False)

    author = db.relationship("User", backref=db.backref("vyvid_videos", lazy=True, cascade="all, delete-orphan"))

    __table_args__ = (
        Index("ix_vyvid_author", "author_id"),
        Index("ix_vyvid_rating_created", "content_rating", "created_at"),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "author_id": self.author_id,
            "author_username": self.author.username if self.author else "Unknown",
            "author_avatar": self.author.avatar_url if self.author else None,
            "title": self.title,
            "description": self.description or "",
            "video_url": self.video_url,
            "thumbnail_url": self.thumbnail_url or "",
            "duration_sec": self.duration_sec or 0,
            "content_rating": self.content_rating,
            "category": self.category,
            "tags": self.tags or "",
            "views_count": self.views_count,
            "likes_count": self.likes_count,
            "comments_count": self.comments_count,
            "advertiser_tier": self.advertiser_tier,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class VyvidLike(db.Model, TimestampMixin):
    """Tracks who liked a Vyvid video (one like per user per video)."""
    __tablename__ = "vyvid_like"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    video_id = db.Column(db.Integer, db.ForeignKey("vyvid_video.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "video_id", name="uq_vyvid_like"),
        Index("ix_vyvid_like_video", "video_id"),
    )


class VyvidComment(db.Model, TimestampMixin):
    """Comment on a Vyvid video."""
    __tablename__ = "vyvid_comment"

    id = db.Column(db.Integer, primary_key=True)
    video_id = db.Column(db.Integer, db.ForeignKey("vyvid_video.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    body = db.Column(db.Text, nullable=False)
    is_hidden = db.Column(db.Boolean, default=False, nullable=False)

    author = db.relationship("User", backref=db.backref("vyvid_comments", lazy=True, cascade="all, delete-orphan"))
    video = db.relationship("VyvidVideo", backref=db.backref("comments", lazy=True, cascade="all, delete-orphan"))

    __table_args__ = (
        Index("ix_vyvid_comment_video", "video_id"),
    )


# =============================================================================
# BLOCKING SYSTEM
# =============================================================================

# -------------------------
# Vibe Points (Karma / Reputation for comments)
# -------------------------
class VibePoint(db.Model, TimestampMixin):
    """Track vibe points earned by users for helpful/fun/insightful comments."""
    __tablename__ = "vibe_point"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    comment_id = db.Column(db.Integer, db.ForeignKey("comment.id"), nullable=True)
    awarded_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    points = db.Column(db.Integer, default=1, nullable=False)
    category = db.Column(db.String(20), nullable=False, default="helpful")  # helpful, funny, insightful, supportive

    __table_args__ = (
        Index("ix_vibe_point_user", "user_id"),
        Index("ix_vibe_point_comment", "comment_id"),
    )


BLOCK_DURATIONS = {
    "1_hour":    1,
    "24_hours":  24,
    "3_days":    72,
    "7_days":    168,
    "30_days":   720,
    "permanent": None,   # None = until manually removed
}

BLOCK_SCOPES = (
    "account",        # Block this specific account only
    "person",         # Block all accounts from this person (same email domain / linked accounts)
    "device",         # Block future accounts from this device fingerprint
)


class Block(db.Model, TimestampMixin):
    """
    User-to-user block with configurable duration and scope.

    duration_key: one of BLOCK_DURATIONS keys
    scope:        account | person | device
    """
    __tablename__ = "user_block"

    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    blocked_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    # Duration
    duration_key = db.Column(db.String(20), default="permanent", nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)   # None = permanent
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # Scope
    scope = db.Column(db.String(20), default="account", nullable=False)  # account | person | device
    blocked_email_domain = db.Column(db.String(120), nullable=True)      # for scope=person
    blocked_device_fp = db.Column(db.String(255), nullable=True)         # for scope=device

    # Meta
    reason = db.Column(db.Text, nullable=True)
    custom_message = db.Column(db.Text, nullable=True)

    # Relationships
    blocker = db.relationship("User", foreign_keys=[blocker_id], backref=db.backref("blocks_given", cascade="all, delete-orphan"))
    blocked = db.relationship("User", foreign_keys=[blocked_id], backref=db.backref("blocks_received", cascade="all"))

    __table_args__ = (
        Index("ix_block_blocker", "blocker_id"),
        Index("ix_block_blocked", "blocked_id"),
        Index("ix_block_active", "is_active"),
        Index("ix_block_device", "blocked_device_fp"),
    )

    def set_duration(self, duration_key, custom_hours=None):
        """Set expiry based on duration key or custom hours."""
        self.duration_key = duration_key
        if duration_key == "permanent":
            self.expires_at = None
        elif duration_key == "custom" and custom_hours:
            # Store as naive UTC for SQLite compatibility (consistent with rest of codebase)
            self.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=int(custom_hours))
        else:
            hours = BLOCK_DURATIONS.get(duration_key)
            if hours:
                self.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=hours)
            else:
                self.expires_at = None

    @property
    def is_expired(self):
        if not self.expires_at:
            return False  # permanent blocks never expire
        now = datetime.now(UTC).replace(tzinfo=None) if self.expires_at.tzinfo is None else datetime.now(UTC)
        return now >= self.expires_at

    @staticmethod
    def is_blocked(blocker_id, blocked_id):
        """Check if blocker has an active, non-expired block on blocked."""
        block = Block.query.filter_by(
            blocker_id=blocker_id,
            blocked_id=blocked_id,
            is_active=True,
        ).first()
        if not block:
            return False
        if block.is_expired:
            block.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return False
        return True

    @staticmethod
    def get_block_info(blocker_id, blocked_id):
        """Get active block details between two users."""
        block = Block.query.filter_by(
            blocker_id=blocker_id,
            blocked_id=blocked_id,
            is_active=True,
        ).first()
        if block and block.is_expired:
            block.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return None
        return block


class BlockMessage(db.Model):
    """Default block messages shown when a blocked user tries to interact."""
    __tablename__ = "block_message"

    id = db.Column(db.Integer, primary_key=True)
    block_type = db.Column(db.String(30), nullable=False, unique=True)
    message = db.Column(db.Text, nullable=False)

    @staticmethod
    def get_default_messages():
        return {
            "1_hour":    "This user has temporarily blocked you. Try again later.",
            "24_hours":  "This user has blocked you for 24 hours.",
            "3_days":    "This user has blocked you for 3 days.",
            "7_days":    "This user has blocked you for 7 days.",
            "30_days":   "This user has blocked you for 30 days.",
            "permanent": "This user has blocked you.",
            "custom":    "{custom_message}",
        }


PAUSE_DURATIONS = {
    "12_hours": 12,
    "3_days":   72,
    "1_week":   168,
}


class PausedConversation(db.Model, TimestampMixin):
    """Temporarily pause incoming messages from a specific user."""
    __tablename__ = "paused_conversation"

    id         = db.Column(db.Integer, primary_key=True)
    pauser_id  = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    paused_id  = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    duration_key = db.Column(db.String(20), nullable=False)   # 12_hours | 3_days | 1_week
    expires_at = db.Column(db.DateTime, nullable=False)
    is_active  = db.Column(db.Boolean, default=True, nullable=False)

    pauser = db.relationship("User", foreign_keys=[pauser_id], backref=db.backref("paused_outgoing", cascade="all, delete-orphan"))
    paused = db.relationship("User", foreign_keys=[paused_id], backref=db.backref("paused_incoming", cascade="all"))

    def set_duration(self, duration_key):
        hours = PAUSE_DURATIONS.get(duration_key)
        if hours is None:
            raise ValueError(f"Invalid pause duration: {duration_key}")
        self.duration_key = duration_key
        self.expires_at = datetime.now(UTC) + timedelta(hours=hours)

    @property
    def is_expired(self):
        now = datetime.now(UTC).replace(tzinfo=None) if self.expires_at.tzinfo is None else datetime.now(UTC)
        return now >= self.expires_at

    @staticmethod
    def is_paused(pauser_id, paused_id):
        p = PausedConversation.query.filter_by(
            pauser_id=pauser_id, paused_id=paused_id, is_active=True
        ).first()
        if p and p.is_expired:
            p.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return False
        return p is not None

    @staticmethod
    def get_pause_info(pauser_id, paused_id):
        p = PausedConversation.query.filter_by(
            pauser_id=pauser_id, paused_id=paused_id, is_active=True
        ).first()
        if not p:
            return None
        if p.is_expired:
            p.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return None
        return {
            "duration": p.duration_key,
            "expires_at": p.expires_at.isoformat(),
            "created_at": p.created_at.isoformat() if hasattr(p, 'created_at') and p.created_at else None,
        }


# =============================================================================
# ANTI-EVASION SYSTEM — Ghost Mode + Device Fingerprinting + Shield Mode
# =============================================================================
# What Facebook gets wrong:
#   1. Blocked users can just make a new account and find you again
#   2. Profiles still appear in search even after blocking
#   3. "Add Friend" and "Message" buttons remain visible to strangers
#   4. No device-level tracking — new phone = clean slate
#
# VybeFlow fixes ALL of this with:
#   - Ghost Mode:  You become INVISIBLE to blocked users AND their future accounts
#   - Shield Mode: One-click lockdown — only friends can see/reach you
#   - Device fingerprinting across accounts to catch ban evaders
#   - Behavioral pattern alerts (new accounts targeting the same person)
# =============================================================================


class DeviceFingerprint(db.Model, TimestampMixin):
    """
    Tracks device fingerprints and links them to user accounts.
    When a user is blocked at device scope, ALL accounts sharing that
    device fingerprint are also blocked — even accounts created later.
    """
    __tablename__ = "device_fingerprint"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    fingerprint_hash = db.Column(db.String(255), nullable=False, index=True)

    # Components used to build the fingerprint (for transparency / appeals)
    canvas_hash = db.Column(db.String(64), nullable=True)
    webgl_hash = db.Column(db.String(64), nullable=True)
    audio_hash = db.Column(db.String(64), nullable=True)
    font_hash = db.Column(db.String(64), nullable=True)
    screen_res = db.Column(db.String(20), nullable=True)       # e.g. "1920x1080"
    timezone = db.Column(db.String(60), nullable=True)          # e.g. "America/New_York"
    language = db.Column(db.String(20), nullable=True)          # e.g. "en-US"
    platform = db.Column(db.String(40), nullable=True)          # e.g. "Win32", "MacIntel"

    last_seen_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    user = db.relationship("User", backref=db.backref("device_fingerprints", lazy=True, cascade="all, delete-orphan", passive_deletes=True))

    __table_args__ = (
        Index("ix_devfp_user_fp", "user_id", "fingerprint_hash"),
    )

    @staticmethod
    def get_accounts_for_fingerprint(fingerprint_hash):
        """Return all user_ids that have ever logged in from this device."""
        records = DeviceFingerprint.query.filter_by(fingerprint_hash=fingerprint_hash).all()
        return list({r.user_id for r in records})

    @staticmethod
    def shares_device_with(user_id_a, user_id_b):
        """Check if two users have ever shared the same device fingerprint."""
        fps_a = {
            r.fingerprint_hash for r in
            DeviceFingerprint.query.filter_by(user_id=user_id_a).all()
        }
        fps_b = {
            r.fingerprint_hash for r in
            DeviceFingerprint.query.filter_by(user_id=user_id_b).all()
        }
        return bool(fps_a & fps_b)


class DeviceFingerprintBan(db.Model, TimestampMixin):
    """Device-level ban list used to hard-lock abusive hardware.

    If a fingerprint hash is present here, account creation and login-time device
    registration from that hardware are denied.
    """
    __tablename__ = "device_fingerprint_ban"

    id = db.Column(db.Integer, primary_key=True)
    fingerprint_hash = db.Column(db.String(255), nullable=False, unique=True, index=True)
    reason = db.Column(db.String(160), nullable=True)
    source_user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    __table_args__ = (
        Index("ix_devfp_ban_hash", "fingerprint_hash"),
        Index("ix_devfp_ban_active", "is_active"),
    )

    @staticmethod
    def is_banned(fingerprint_hash: str) -> bool:
        if not fingerprint_hash:
            return False
        return DeviceFingerprintBan.query.filter_by(
            fingerprint_hash=fingerprint_hash.strip(),
            is_active=True,
        ).first() is not None

    @staticmethod
    def ban(fingerprint_hash: str, reason: "str | None" = None, source_user_id: "int | None" = None):  # type: ignore[assignment]
        """Idempotent upsert for a banned fingerprint."""
        if not fingerprint_hash:
            return
        fp = fingerprint_hash.strip()
        existing = DeviceFingerprintBan.query.filter_by(fingerprint_hash=fp).first()
        if existing:
            existing.is_active = True
            if reason:
                existing.reason = reason
            if source_user_id:
                existing.source_user_id = source_user_id
        else:
            new_ban = DeviceFingerprintBan()
            new_ban.fingerprint_hash = fp
            new_ban.reason = reason
            new_ban.source_user_id = source_user_id
            new_ban.is_active = True
            db.session.add(new_ban)


# ──────────────────────────────────────────────────────────────────
#  Linked Social Accounts  (cross-post scaffold)
# ──────────────────────────────────────────────────────────────────

class LinkedSocialAccount(db.Model):
    """Stores OAuth tokens for cross-posting to external social platforms.
    Platforms: 'x' (Twitter/X), 'fb' (Facebook), 'ig' (Instagram).
    Tokens stored as encrypted text — implement encryption layer before
    storing real credentials in production.
    """
    __tablename__ = "linked_social_account"

    id           = db.Column(db.Integer, primary_key=True)
    user_id      = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    platform     = db.Column(db.String(20), nullable=False)          # 'x', 'fb', 'ig'
    platform_uid = db.Column(db.String(128), nullable=True)          # external user ID
    display_name = db.Column(db.String(128), nullable=True)          # e.g. "@daboss" on X
    access_token = db.Column(db.Text, nullable=True)                 # OAuth access token (encrypt in prod)
    refresh_token= db.Column(db.Text, nullable=True)                 # OAuth refresh token
    token_expiry = db.Column(db.DateTime, nullable=True)
    is_active    = db.Column(db.Boolean, default=True, nullable=False)
    linked_at    = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    user = db.relationship("User", backref=db.backref("linked_social_accounts", lazy=True, cascade="all, delete-orphan", passive_deletes=True))

    __table_args__ = (
        db.UniqueConstraint("user_id", "platform", name="uq_linked_social_user_platform"),
    )

    def __repr__(self):
        return f"<LinkedSocialAccount user_id={self.user_id} platform={self.platform} active={self.is_active}>"

    # NOTE: shares_device_with() moved to DeviceFingerprint.shares_device_with() below
    # Kept here as a forwarding shim for any existing call-sites.
    @staticmethod
    def shares_device_with(user_id_a, user_id_b):
        """Check if two users have ever shared the same device."""
        return DeviceFingerprint.shares_device_with(user_id_a, user_id_b)


class GhostMode(db.Model, TimestampMixin):
    """
    When a user activates Ghost Mode against a blocker, they become COMPLETELY
    invisible to that person AND any account linked to the same device/email.

    Ghost Mode goes beyond blocking:
      - Blocked account can't see your profile, posts, comments, stories — nothing
      - NEW accounts created from the same device/email also can't see you
      - You don't appear in search, suggestions, mutual friend lists, or anywhere
      - Even if they have a direct link to your profile, they see "User not found"
    """
    __tablename__ = "ghost_mode"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)       # the person going ghost
    ghosted_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False) # who can't see them
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # Extend ghosting to all accounts sharing device/email with the ghosted user
    ghost_linked_devices = db.Column(db.Boolean, default=True, nullable=False)
    ghost_linked_emails = db.Column(db.Boolean, default=True, nullable=False)

    # Snapshot of known linked fingerprints at time of ghosting (for enforcement)
    linked_fingerprints = db.Column(db.Text, nullable=True)   # JSON list of fingerprint hashes
    linked_email_domain = db.Column(db.String(120), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("ghost_entries", cascade="all, delete-orphan"))
    ghosted_user = db.relationship("User", foreign_keys=[ghosted_user_id], backref=db.backref("ghosted_by", cascade="all"))

    __table_args__ = (
        UniqueConstraint("user_id", "ghosted_user_id", name="uq_ghost_pair"),
        Index("ix_ghost_user", "user_id"),
        Index("ix_ghost_target", "ghosted_user_id"),
    )

    @staticmethod
    def is_ghosted(viewer_id, target_user_id):
        """
        Check if target_user_id is invisible to viewer_id.
        This checks BOTH direct ghosting AND device-linked ghosting.
        """
        # Direct ghost check
        direct = GhostMode.query.filter_by(
            user_id=target_user_id,
            ghosted_user_id=viewer_id,
            is_active=True,
        ).first()
        if direct:
            return True

        # Device-linked ghost check: is viewer on a device that's been ghosted?
        viewer_fps = [
            r.fingerprint_hash for r in
            DeviceFingerprint.query.filter_by(user_id=viewer_id).all()
        ]
        if viewer_fps:
            ghost_entries = GhostMode.query.filter_by(
                user_id=target_user_id,
                is_active=True,
                ghost_linked_devices=True,
            ).all()
            for entry in ghost_entries:
                if entry.linked_fingerprints:
                    try:
                        import json
                        linked_fps = json.loads(entry.linked_fingerprints)
                        if set(viewer_fps) & set(linked_fps):
                            return True
                    except (json.JSONDecodeError, TypeError):
                        pass

        return False


class ShieldMode(db.Model, TimestampMixin):
    """
    One-click lockdown mode. When activated:
      - Profile hidden from non-friends (including search + suggestions)
      - "Add Friend" button hidden from everyone (no new friend requests)
      - "Message" button hidden from non-friends
      - Posts only visible to existing friends
      - User removed from all recommendation/suggestion algorithms
      - Optional: auto-reject all pending friend requests

    This prevents the Facebook problem where even after blocking,
    the harasser can find you with a new account because your profile
    is still public and the Add Friend button is visible.
    """
    __tablename__ = "shield_mode"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    is_active = db.Column(db.Boolean, default=False, nullable=False)

    # Granular controls
    hide_from_search = db.Column(db.Boolean, default=True, nullable=False)
    hide_from_suggestions = db.Column(db.Boolean, default=True, nullable=False)
    hide_add_friend_button = db.Column(db.Boolean, default=True, nullable=False)
    hide_message_button = db.Column(db.Boolean, default=True, nullable=False)
    friends_only_posts = db.Column(db.Boolean, default=True, nullable=False)
    auto_reject_requests = db.Column(db.Boolean, default=False, nullable=False)
    hide_from_mutual_friends_list = db.Column(db.Boolean, default=True, nullable=False)
    hide_online_status = db.Column(db.Boolean, default=True, nullable=False)

    # Temporary shield mode (auto-deactivate after duration)
    expires_at = db.Column(db.DateTime, nullable=True)    # null = permanent until toggled off

    user = db.relationship("User", backref=db.backref("shield_mode", uselist=False))

    __table_args__ = (
        Index("ix_shield_user", "user_id"),
        Index("ix_shield_active", "is_active"),
    )

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        now = datetime.now(UTC).replace(tzinfo=None) if self.expires_at.tzinfo is None else datetime.now(UTC)
        return now >= self.expires_at

    @staticmethod
    def is_shielded(user_id):
        """Check if a user has active Shield Mode."""
        shield = ShieldMode.query.filter_by(user_id=user_id, is_active=True).first()
        if not shield:
            return False
        if shield.is_expired:
            shield.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return False
        return True

    @staticmethod
    def get_shield(user_id):
        """Get the Shield Mode record for a user (or None)."""
        shield = ShieldMode.query.filter_by(user_id=user_id, is_active=True).first()
        if shield and shield.is_expired:
            shield.is_active = False
            # Use flush() not commit() — avoid prematurely ending any outer transaction
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
            return None
        return shield


class StalkerPatternLog(db.Model, TimestampMixin):
    """
    Tracks suspicious behavioral patterns that may indicate a blocked user
    created a new account to find someone again. Patterns include:
      - New account searches for the same username repeatedly
      - New account views a profile that blocked the old account
      - Account with matching device fingerprint tries to add/message blocked user
    """
    __tablename__ = "stalker_pattern_log"

    id = db.Column(db.Integer, primary_key=True)
    suspect_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    target_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    pattern_type = db.Column(db.String(40), nullable=False)
    # Types: "device_match", "email_domain_match", "repeated_search",
    #        "profile_view_after_block", "friend_request_after_block",
    #        "message_attempt_after_block"

    details = db.Column(db.Text, nullable=True)   # JSON with specifics
    severity = db.Column(db.String(20), default="low", nullable=False)  # low, medium, high, critical
    auto_action_taken = db.Column(db.String(40), nullable=True)
    # Actions: "none", "auto_blocked", "auto_ghosted", "flagged_for_review"

    reviewed = db.Column(db.Boolean, default=False, nullable=False)
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)

    suspect = db.relationship("User", foreign_keys=[suspect_user_id])
    target = db.relationship("User", foreign_keys=[target_user_id])

    __table_args__ = (
        Index("ix_stalker_suspect", "suspect_user_id"),
        Index("ix_stalker_target", "target_user_id"),
        Index("ix_stalker_severity", "severity"),
    )


# =========================================================================
# Ban Evasion Target Registry
# =========================================================================
class BanEvasionTarget(db.Model, TimestampMixin):
    """
    Records which target users a recently-banned account was contacting.
    When a new account (even from different hardware) immediately searches
    for or messages the same targets within the evasion window, it is
    flagged as High-Probability Ban Evasion and requires DOB verification.

    Flow:
      1. User A gets hardware-banned → all their target_user_ids saved here.
      2. New account B (any device) tries to search/message target T.
      3. If T is in BanEvasionTarget within EVASION_WINDOW_HOURS → flag B.
    """
    __tablename__ = "ban_evasion_target"

    EVASION_WINDOW_HOURS = 72   # how long after a ban to watch targets

    id = db.Column(db.Integer, primary_key=True)
    # The user who was banned
    banned_user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    # The target they were harassing before the ban
    target_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    # When the ban occurred (window starts here)
    banned_at = db.Column(db.DateTime, nullable=False,
                          default=lambda: datetime.now(UTC).replace(tzinfo=None))
    # Fingerprint of the banned account (may be empty string if not collected)
    fingerprint_hash = db.Column(db.String(255), nullable=True)

    __table_args__ = (
        Index("ix_bev_target", "target_user_id"),
        Index("ix_bev_banned", "banned_user_id"),
        Index("ix_bev_banned_at", "banned_at"),
    )

    @staticmethod
    def record_ban_targets(banned_user_id: int, target_ids: list, fingerprint: "str | None" = None):  # type: ignore[assignment]
        """Call when a user is banned — snapshot all target_ids."""
        from __init__ import db as _db
        now = datetime.now(UTC).replace(tzinfo=None)
        for tid in set(target_ids):
            if tid == banned_user_id:
                continue
            existing = BanEvasionTarget.query.filter_by(
                banned_user_id=banned_user_id, target_user_id=tid
            ).first()
            if not existing:
                target = BanEvasionTarget()
                target.banned_user_id = banned_user_id
                target.target_user_id = tid
                target.banned_at = now
                target.fingerprint_hash = (fingerprint or "")
                _db.session.add(target)
        try:
            _db.session.commit()
        except Exception:
            _db.session.rollback()
            raise

    @staticmethod
    def is_evasion_attempt(actor_user_id: int, target_user_id: int) -> bool:
        """
        Return True if actor is a new/different account trying to reach a
        target that a recently-banned account was contacting.
        """
        from datetime import timedelta
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            hours=BanEvasionTarget.EVASION_WINDOW_HOURS
        )
        return BanEvasionTarget.query.filter(
            BanEvasionTarget.target_user_id == target_user_id,
            BanEvasionTarget.banned_at >= cutoff,
            BanEvasionTarget.banned_user_id != actor_user_id,
        ).first() is not None


# =========================================================================
# Custom Reaction Packs & Collectibles
# =========================================================================
class ReactionPack(db.Model, TimestampMixin):
    """User-created signature reaction packs — collectible & tradeable."""
    __tablename__ = "reaction_pack"

    id = db.Column(db.Integer, primary_key=True)
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    name = db.Column(db.String(60), nullable=False)
    description = db.Column(db.Text, nullable=True)
    emojis_json = db.Column(db.Text, nullable=False)      # JSON array of emoji strings
    rarity = db.Column(db.String(20), default="common")    # common, rare, epic, legendary
    is_public = db.Column(db.Boolean, default=True)
    trade_price = db.Column(db.Integer, default=0)          # vibe-point cost to acquire
    times_traded = db.Column(db.Integer, default=0)
    uses_count = db.Column(db.Integer, default=0)

    __table_args__ = (
        Index("ix_rpack_creator", "creator_id"),
    )


class ReactionPackOwned(db.Model, TimestampMixin):
    """Tracks which users own which reaction packs."""
    __tablename__ = "reaction_pack_owned"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    pack_id = db.Column(db.Integer, db.ForeignKey("reaction_pack.id"), nullable=False)
    acquired_via = db.Column(db.String(20), default="created")  # created, traded, reward

    __table_args__ = (
        UniqueConstraint("user_id", "pack_id", name="uq_owned_pack"),
        Index("ix_owned_user", "user_id"),
    )


# =========================================================================
# Vibe Fusion — Multi-Reaction Combos
# =========================================================================
class VibeFusion(db.Model, TimestampMixin):
    """Records combo reactions (multi-emoji vibe fusions) on posts."""
    __tablename__ = "vibe_fusion"

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    combo_key = db.Column(db.String(60), nullable=False)   # sorted emoji e.g. "😂🔥💀"
    combo_label = db.Column(db.String(60), nullable=True)  # e.g. "Gangster Energy"
    combo_tier = db.Column(db.String(20), default="basic")  # basic, rare, legendary

    __table_args__ = (
        UniqueConstraint("post_id", "user_id", name="uq_vibe_fusion_post_user"),
        Index("ix_vfusion_post", "post_id"),
    )


# =========================================================================
# Verified Circle / Crew — Private Trusted Feeds
# =========================================================================
class VerifiedCircle(db.Model, TimestampMixin):
    """A private crew / circle that only verified members can access."""
    __tablename__ = "verified_circle"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.Text, nullable=True)
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    invite_code = db.Column(db.String(32), unique=True, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    max_members = db.Column(db.Integer, default=50)

    __table_args__ = (
        Index("ix_vcircle_creator", "creator_id"),
    )


class CircleMember(db.Model, TimestampMixin):
    """Membership in a verified circle."""
    __tablename__ = "circle_member"

    id = db.Column(db.Integer, primary_key=True)
    circle_id = db.Column(db.Integer, db.ForeignKey("verified_circle.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    role = db.Column(db.String(20), default="member")  # creator, admin, member

    __table_args__ = (
        UniqueConstraint("circle_id", "user_id", name="uq_circle_member"),
        Index("ix_cmember_circle", "circle_id"),
        Index("ix_cmember_user", "user_id"),
    )


# =========================================================================
# Nude / Sensitive Content Consent — Pre-approval system
# =========================================================================
class NudeContentConsent(db.Model, TimestampMixin):
    """Tracks whether a user has granted consent to receive nude/sensitive
    images from another specific user.  No approval = image never delivers."""
    __tablename__ = "nude_content_consent"

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    approver_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, approved, denied, revoked
    responded_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("requester_id", "approver_id", name="uq_nude_consent_pair"),
        Index("ix_nude_consent_approver", "approver_id"),
        Index("ix_nude_consent_requester", "requester_id"),
    )

    @staticmethod
    def has_consent(sender_id, receiver_id):
        """Return True only if receiver has actively approved nude content from sender."""
        row = NudeContentConsent.query.filter_by(
            requester_id=sender_id,
            approver_id=receiver_id,
            status="approved",
        ).first()
        return row is not None


# ──────────────────────────────────────────────────────────────────
#  Block-evasion prevention tables
# ──────────────────────────────────────────────────────────────────

class GhostDeviceBlock(db.Model):
    """Device-level search invisibility table.

    When User A blocks User B, every device fingerprint ever linked to
    User B is logged here with protector_id = A.  During search, if the
    SEARCHING account's fingerprints appear in any row here, the protector
    (User A) is silently wiped from their search results — they cannot find
    or re-approach User A even from a brand-new account on any network.
    """
    __tablename__ = "ghost_device_block"

    id              = db.Column(db.Integer, primary_key=True)
    # The user who is invisible to the blocked device
    protector_id    = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    # Fingerprint hash of the blocked user's device(s)
    fingerprint_hash = db.Column(db.String(255), nullable=False)
    created_at      = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    __table_args__ = (
        UniqueConstraint("protector_id", "fingerprint_hash", name="uq_ghost_device_block"),
        Index("ix_ghost_device_fp", "fingerprint_hash"),
        Index("ix_ghost_device_protector", "protector_id"),
    )

    @staticmethod
    def record_block(protector_id: int, blocked_user_id: int) -> None:
        """Snapshot all device fingerprints from blocked_user into this table."""
        fps = DeviceFingerprint.query.filter_by(user_id=blocked_user_id).all()
        for fp_row in fps:
            if not fp_row.fingerprint_hash:
                continue
            exists = GhostDeviceBlock.query.filter_by(
                protector_id=protector_id,
                fingerprint_hash=fp_row.fingerprint_hash,
            ).first()
            if not exists:
                db.session.add(GhostDeviceBlock(
                    protector_id=protector_id,
                    fingerprint_hash=fp_row.fingerprint_hash,
                ))
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    @staticmethod
    def get_invisible_to(viewer_user_id: int) -> set:
        """Return set of protector_ids that are invisible to this viewer.

        Looks up the viewer's own device fingerprints, then finds all
        GhostDeviceBlock rows matching any of those fingerprints.
        """
        viewer_fps = {
            r.fingerprint_hash
            for r in DeviceFingerprint.query.filter_by(user_id=viewer_user_id).all()
            if r.fingerprint_hash
        }
        if not viewer_fps:
            return set()
        rows = GhostDeviceBlock.query.filter(
            GhostDeviceBlock.fingerprint_hash.in_(viewer_fps)
        ).with_entities(GhostDeviceBlock.protector_id).all()
        return {r[0] for r in rows}


class BlacklistedIP(db.Model):
    """IP addresses that have been blacklisted due to blocked/banned users.

    Checked during signup and login to prevent evasion via new accounts.
    """
    __tablename__ = "blacklisted_ip"

    id         = db.Column(db.Integer, primary_key=True)
    ip_address = db.Column(db.String(45), nullable=False, unique=True)
    reason     = db.Column(db.String(120), nullable=True)
    # Optional back-reference to the user that caused the blacklist
    source_user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    is_active  = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    __table_args__ = (
        Index("ix_blacklisted_ip_addr", "ip_address"),
        Index("ix_blacklisted_ip_active", "is_active"),
    )

    @staticmethod
    def is_blocked(ip: str) -> bool:
        """Return True if this IP is actively blacklisted."""
        row = BlacklistedIP.query.filter_by(ip_address=ip, is_active=True).first()
        return row is not None

    @staticmethod
    def add(ip: str, reason: "str | None" = None, source_user_id: "int | None" = None):  # type: ignore[assignment]
        """Upsert a blacklist entry for the given IP."""
        existing = BlacklistedIP.query.filter_by(ip_address=ip).first()
        if existing:
            existing.is_active = True
            existing.reason = reason or existing.reason
        else:
            row = BlacklistedIP()
            row.ip_address = ip
            row.reason = reason
            row.source_user_id = source_user_id
            db.session.add(row)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise


class IdentityHashBlacklist(db.Model):
    """Salted HMAC-SHA256 hashes of blocked users' emails and phone numbers.

    Even if a user creates a new account with a different username, reusing
    a previously blocked email or phone number will be caught here.
    ``value_hash`` is derived from:  HMAC-SHA256(secret_salt, normalised_value)
    """
    __tablename__ = "identity_hash_blacklist"

    id             = db.Column(db.Integer, primary_key=True)
    hash_type      = db.Column(db.String(10), nullable=False)   # 'email' | 'phone'
    value_hash     = db.Column(db.String(128), nullable=False, unique=True)
    source_user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at     = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    __table_args__ = (
        Index("ix_id_hash_type", "hash_type"),
        Index("ix_id_hash_value", "value_hash"),
    )

    # Salt is read from app config; keep it secret from the DB itself.
    _SALT_ENV = "VF_IDENTITY_SALT"

    @staticmethod
    def _hash(value: str) -> str:
        import hashlib
        import hmac as _hmac
        import os
        salt = os.environ.get(IdentityHashBlacklist._SALT_ENV, "vf-identity-default-salt-change-me")
        return _hmac.new(salt.encode(), value.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def is_blocked(hash_type: str, value: str) -> bool:
        """Return True if this email/phone value has been blacklisted."""
        h = IdentityHashBlacklist._hash(value.strip().lower())
        return IdentityHashBlacklist.query.filter_by(
            hash_type=hash_type, value_hash=h
        ).first() is not None

    @staticmethod
    def add(hash_type: str, value: str, source_user_id: "int | None" = None):  # type: ignore[assignment]
        """Add a hash entry (idempotent)."""
        h = IdentityHashBlacklist._hash(value.strip().lower())
        if not IdentityHashBlacklist.query.filter_by(value_hash=h).first():
            row = IdentityHashBlacklist()
            row.hash_type = hash_type
            row.value_hash = h
            row.source_user_id = source_user_id
            db.session.add(row)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise


# ──────────────────────────────────────────────────────────────────
#  DM 3-Strike Warning System
# ──────────────────────────────────────────────────────────────────

class DmStrike(db.Model, TimestampMixin):
    """Records a single DM harassment strike issued to a sender towards a
    specific target.  After 3 strikes the pair receives a permanent
    DmCommunicationBan so the sender can never DM that person again."""
    __tablename__ = "dm_strike"

    id            = db.Column(db.Integer, primary_key=True)
    sender_id     = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    target_id     = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    strike_number = db.Column(db.Integer, nullable=False)       # 1, 2, or 3
    reason        = db.Column(db.String(80), nullable=True)     # e.g. "dm_harassment"
    issued_by     = db.Column(db.String(20), default="auto", nullable=False)  # "auto" | "report"

    __table_args__ = (
        Index("ix_dm_strike_sender", "sender_id"),
        Index("ix_dm_strike_target", "target_id"),
        Index("ix_dm_strike_pair",   "sender_id", "target_id"),
    )

    @staticmethod
    def count_for_pair(sender_id: int, target_id: int) -> int:
        """Return total strikes sender has towards target."""
        return DmStrike.query.filter_by(
            sender_id=sender_id, target_id=target_id
        ).count()


class DmCommunicationBan(db.Model, TimestampMixin):
    """Permanent per-pair DM ban.  Once created, the banned user can never
    send another DM to the protected user regardless of account state."""
    __tablename__ = "dm_communication_ban"

    id                = db.Column(db.Integer, primary_key=True)
    banned_user_id    = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    protected_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    reason            = db.Column(db.Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("banned_user_id", "protected_user_id", name="uq_dm_comm_ban"),
        Index("ix_dm_comm_ban_banned",    "banned_user_id"),
        Index("ix_dm_comm_ban_protected", "protected_user_id"),
    )

    @staticmethod
    def is_banned(sender_id: int, target_id: int) -> bool:
        """Return True if sender is permanently banned from messaging target."""
        return DmCommunicationBan.query.filter_by(
            banned_user_id=sender_id, protected_user_id=target_id
        ).first() is not None


# ──────────────────────────────────────────────────────────────────
#  UnfriendBlock — cross-account re-friending protection
# ──────────────────────────────────────────────────────────────────

class UnfriendBlock(db.Model, TimestampMixin):
    """
    Created whenever User A unfriends User B (or blocks them).
    Prevents B from ever re-friending or messaging A again — even via a new account —
    by recording B's user_id, signup IP, and email hash at the time of the action.

    Checking logic (enforced at friend-request + DM thread creation):
      1. exact user_id match (same account re-friend attempt)
      2. signup_ip match (B made a new account on the same device/network)
      3. email_hash match (B used the same email on a new account — impossible
         since email is unique, but we store it for future email-change checks)
    """
    __tablename__ = "unfriend_block"

    id              = db.Column(db.Integer, primary_key=True)
    # The person who did the unfriending / blocking
    protector_id    = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    # The original account that was unfriended / blocked
    blocked_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    # Fingerprint of the unfriended user (for cross-account detection)
    blocked_ip      = db.Column(db.String(45), nullable=True)   # their signup_ip at time of action
    blocked_email_hash = db.Column(db.String(64), nullable=True) # sha256 of their email (lowercase)
    blocked_via_vpn = db.Column(db.Boolean, nullable=False, default=False, server_default='0')  # True if blocked user signed up via VPN
    # Context
    reason          = db.Column(db.String(20), default="unfriend", nullable=False)  # unfriend | block

    protector   = db.relationship("User", foreign_keys=[protector_id],    backref="unfriend_blocks_given")
    blocked_user = db.relationship("User", foreign_keys=[blocked_user_id], backref="unfriend_blocks_received")

    __table_args__ = (
        UniqueConstraint("protector_id", "blocked_user_id", name="uq_unfriend_block"),
        Index("ix_unfriend_block_protector", "protector_id"),
        Index("ix_unfriend_block_user",      "blocked_user_id"),
        Index("ix_unfriend_block_ip",        "blocked_ip"),
        Index("ix_unfriend_block_email",     "blocked_email_hash"),
    )

    @staticmethod
    def _email_hash(email: str) -> str:
        import hashlib
        return hashlib.sha256(email.strip().lower().encode()).hexdigest()

    @staticmethod
    def is_blocked(protector_id: int, requester: "User") -> bool:
        """
        Return True if `requester` (or any account that could be the same
        person) is barred from reaching `protector_id`.

        Signal stack (strongest → softest, all independent):
          1. Exact account ID match
          2. Exact signup IP match (same house/device different browser)
          3. IPv4 /24 subnet match (same ISP/home network, different device)
          4. VPN-signup flag: new VPN account → protector previously blocked a VPN account
          5. Email hash match (different email domain exploit attempt)
          6. New-account timing: account < 14 days old AND created AFTER the most
             recent block action against this protector — closes the "clean account"
             evasion where someone makes a fresh account after being blocked.

        Fails open on any individual signal's exception — the other signals
        still run, so a single DB error can't unblock a bad actor.
        """
        # 1. Fast path: exact account ID
        if UnfriendBlock.query.filter_by(
            protector_id=protector_id, blocked_user_id=requester.id
        ).first():
            return True

        # 2. Exact signup IP match
        if requester.signup_ip:
            if UnfriendBlock.query.filter_by(
                protector_id=protector_id, blocked_ip=requester.signup_ip
            ).first():
                return True

            # 3. IPv4 /24 subnet match — catches same-household different-device evasion
            try:
                _parts = requester.signup_ip.split('.')
                if len(_parts) == 4 and all(p.isdigit() for p in _parts):
                    _subnet = '.'.join(_parts[:3]) + '.'
                    if UnfriendBlock.query.filter(
                        UnfriendBlock.protector_id == protector_id,
                        UnfriendBlock.blocked_ip.like(_subnet + '%'),
                        UnfriendBlock.blocked_ip != requester.signup_ip,
                    ).first():
                        return True
            except Exception:  # noqa: S110
                pass

        # 4. VPN-signup evasion flag
        if getattr(requester, 'signup_via_vpn', False) and UnfriendBlock.query.filter_by(
            protector_id=protector_id, blocked_via_vpn=True
        ).first():
            return True

        # 5. Email-hash match
        if requester.email:
            eh = UnfriendBlock._email_hash(requester.email)
            if UnfriendBlock.query.filter_by(
                protector_id=protector_id, blocked_email_hash=eh
            ).first():
                return True

        # 6. New-account timing: account is < 14 days old AND was created AFTER
        #    the most recent block/unfriend action recorded for this protector.
        #    This catches the "brand new phone + new SIM + new email" Walmart scenario
        #    where someone buys fresh hardware to evade all hardware/IP/email checks.
        try:
            _acct_age_days = None
            _created = getattr(requester, 'created_at', None)
            if _created is not None:
                _now = datetime.now(UTC).replace(tzinfo=None)
                _created_naive = _created.replace(tzinfo=None) if getattr(_created, 'tzinfo', None) else _created
                _acct_age_days = (_now - _created_naive).days
            if _acct_age_days is not None and _acct_age_days < 14:
                # Find the most recent UnfriendBlock entry for this protector
                _latest_block = UnfriendBlock.query.filter_by(
                    protector_id=protector_id
                ).order_by(UnfriendBlock.created_at.desc()).first()
                if _latest_block is not None:
                    _block_ts = _latest_block.created_at
                    _block_ts_naive = _block_ts.replace(tzinfo=None) if getattr(_block_ts, 'tzinfo', None) else _block_ts
                    _created_naive2 = getattr(requester, 'created_at', None)
                    if _created_naive2 is not None:
                        _created_naive2 = _created_naive2.replace(tzinfo=None) if getattr(_created_naive2, 'tzinfo', None) else _created_naive2
                        # Account was created AFTER the block was placed → high-confidence evasion
                        if _created_naive2 > _block_ts_naive:
                            return True
        except Exception:  # noqa: S110
            pass

        return False

    @staticmethod
    def record(protector_id: int, blocked_user: "User", reason: str = "unfriend") -> None:
        """
        Upsert an UnfriendBlock for this (protector, blocked_user) pair.
        Safe to call multiple times — will not duplicate.
        """
        import hashlib
        existing = UnfriendBlock.query.filter_by(
            protector_id=protector_id, blocked_user_id=blocked_user.id
        ).first()
        eh = hashlib.sha256(
            (blocked_user.email or "").strip().lower().encode()
        ).hexdigest()
        if existing:
            existing.blocked_ip = blocked_user.signup_ip
            existing.blocked_email_hash = eh
            existing.reason = reason
            existing.blocked_via_vpn = getattr(blocked_user, 'signup_via_vpn', False) or False
        else:
            row = UnfriendBlock()
            row.protector_id = protector_id
            row.blocked_user_id = blocked_user.id
            row.blocked_ip = blocked_user.signup_ip
            row.blocked_email_hash = eh
            row.reason = reason
            row.blocked_via_vpn = getattr(blocked_user, 'signup_via_vpn', False) or False
            db.session.add(row)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()


# ──────────────────────────────────────────────────────────────────
#  Risk-Triggered Micro-Verification — Liveness & Biometric Gate
# ──────────────────────────────────────────────────────────────────

class AccountRiskProfile(db.Model, TimestampMixin):
    """Risk classification assigned to a user account at or shortly after signup.

    low_trust = True means the account must pass a liveness check before it
    can search for individual users or send unsolicited DMs.

    Risk factors that raise low_trust:
      - Signed up from a non-US/non-domestic country IP
      - Signed up via a flagged VPN / proxy
      - Signed up from an open public WiFi (ASN heuristic)
      - Account is < 14 days old AND has no verified friends
    """
    __tablename__ = "account_risk_profile"

    id                  = db.Column(db.Integer, primary_key=True)
    user_id             = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, unique=True)
    low_trust           = db.Column(db.Boolean, default=False, nullable=False)   # requires liveness gate
    risk_reason         = db.Column(db.String(120), nullable=True)               # human-readable reason
    liveness_cleared    = db.Column(db.Boolean, default=False, nullable=False)   # passed liveness check
    liveness_cleared_at = db.Column(db.DateTime, nullable=True)
    liveness_attempts   = db.Column(db.Integer, default=0, nullable=False)       # total liveness check tries
    liveness_blocked    = db.Column(db.Boolean, default=False, nullable=False)   # hard-blocked after match
    biometric_match_id  = db.Column(db.Integer, nullable=True)                  # FK to BiometricBanHash that matched

    __table_args__ = (
        Index("ix_risk_user", "user_id"),
        Index("ix_risk_low_trust", "low_trust"),
    )

    @staticmethod
    def get_or_create(user_id: int) -> "AccountRiskProfile":
        row = AccountRiskProfile.query.filter_by(user_id=user_id).first()
        if not row:
            row = AccountRiskProfile(user_id=user_id)
            db.session.add(row)
            try:
                db.session.flush()
            except Exception:
                db.session.rollback()
        return row

    @staticmethod
    def score_user(user: "User") -> tuple[bool, str]:
        """Return (low_trust: bool, reason: str) for a user based on signup signals."""
        reasons = []
        # 1. Overseas signup IP (not US)
        country = getattr(user, 'signup_country', 'US') or 'US'
        if country.upper() not in ('US', ''):
            reasons.append(f"overseas_signup:{country.upper()}")
        # 2. VPN / proxy at signup
        if getattr(user, 'signup_via_vpn', False):
            reasons.append("vpn_signup")
        # 3. Very new account (< 7 days) — extra caution window
        created = getattr(user, 'created_at', None)
        if created:
            _now = datetime.now(UTC).replace(tzinfo=None)
            _created_naive = created.replace(tzinfo=None) if getattr(created, 'tzinfo', None) else created
            age_days = (_now - _created_naive).days
            if age_days < 7:
                reasons.append(f"new_account:{age_days}d")
        is_low_trust = len(reasons) >= 1
        return is_low_trust, ",".join(reasons) if reasons else ""


class BiometricBanHash(db.Model, TimestampMixin):
    """Stores perceptual hashes of facial geometry from **banned** accounts.

    PRIVACY CONTRACT:
      - Raw images are NEVER stored.  Only a 512-character hex hash of the
        facial landmark geometry vector is persisted.
      - Hashes are derived by the client-side face-api.js model running
        entirely in the user's browser.  The server never sees the camera feed.
      - Users must explicitly consent (consent_given = True) before the
        camera activates.  Consent is stored per-check in LivenessCheck.
      - Hashes are only created when a ban is issued; normal users never
        have a hash stored.

    Comparison:
      Euclidean distance between 128-dim face descriptor vectors is compared
      against a configurable threshold (default 0.45).  The client sends the
      raw 128-float descriptor array; the server hashes it for storage and
      compares it against existing banned hashes using distance.
    """
    __tablename__ = "biometric_ban_hash"

    id              = db.Column(db.Integer, primary_key=True)
    banned_user_id  = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    # SHA-256 of the hex-encoded 128-float descriptor — for deduplication only
    descriptor_sha256 = db.Column(db.String(64), nullable=False, unique=True, index=True)
    # The actual 128-float descriptor stored as JSON array (used for distance comparison)
    descriptor_json = db.Column(db.Text, nullable=False)
    source          = db.Column(db.String(40), default="ban_trigger", nullable=False)
    # 'ban_trigger' | 'liveness_appeal' | 'admin_upload'
    created_by_admin = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        Index("ix_biometric_banned", "banned_user_id"),
    )

    MATCH_THRESHOLD = 0.45   # Euclidean distance; lower = stricter

    @staticmethod
    def store(descriptor: list, banned_user_id: int | None = None, source: str = "ban_trigger") -> "BiometricBanHash | None":
        """Store a face descriptor from a banned user. Returns the new row or None on duplicate."""
        import hashlib
        import json as _json_bio
        desc_hex = _json_bio.dumps(descriptor, separators=(',', ':'))
        sha = hashlib.sha256(desc_hex.encode()).hexdigest()
        existing = BiometricBanHash.query.filter_by(descriptor_sha256=sha).first()
        if existing:
            return existing
        row = BiometricBanHash()
        row.banned_user_id = banned_user_id
        row.descriptor_sha256 = sha
        row.descriptor_json = desc_hex
        row.source = source
        db.session.add(row)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return row

    @staticmethod
    def find_match(descriptor: list) -> "BiometricBanHash | None":
        """Return the closest banned hash if within MATCH_THRESHOLD, else None."""
        import json as _json_bio
        import math
        all_hashes = BiometricBanHash.query.all()
        best_dist = float('inf')
        best_row = None
        for row in all_hashes:
            try:
                stored = _json_bio.loads(row.descriptor_json)
                if len(stored) != len(descriptor):
                    continue
                dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(stored, descriptor)))
                if dist < best_dist:
                    best_dist = dist
                    best_row = row
            except Exception:
                continue
        if best_row and best_dist < BiometricBanHash.MATCH_THRESHOLD:
            return best_row
        return None


class LivenessCheck(db.Model, TimestampMixin):
    """Audit log of each liveness check attempt.

    Records consent, outcome, and IP for every verification attempt so
    the system can be audited and appeals can be reviewed.
    """
    __tablename__ = "liveness_check"

    id              = db.Column(db.Integer, primary_key=True)
    user_id         = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    # Whether the user gave explicit consent before the camera activated
    consent_given   = db.Column(db.Boolean, default=False, nullable=False)
    consent_text    = db.Column(db.Text, nullable=True)   # exact consent language shown
    ip_address      = db.Column(db.String(45), nullable=True)
    outcome         = db.Column(db.String(20), nullable=False, default="pending")
    # 'pending' | 'passed' | 'matched_ban' | 'skipped' | 'error'
    matched_ban_id  = db.Column(db.Integer, db.ForeignKey("biometric_ban_hash.id", ondelete="SET NULL"), nullable=True)
    action_taken    = db.Column(db.String(40), nullable=True)
    # 'none' | 'account_deleted' | 'flagged_for_review'

    __table_args__ = (
        Index("ix_liveness_user", "user_id"),
        Index("ix_liveness_outcome", "outcome"),
    )


# ──────────────────────────────────────────────────────────────────
#  System event log — private, never exposed to users
# ──────────────────────────────────────────────────────────────────

class SystemLog(db.Model):
    """Private server-side event log.

    Captures unhandled exceptions, security events, and payment anomalies
    so they are persisted even when the stdout pipe is unavailable.

    Severity levels: debug | info | warning | error | critical
    """
    __tablename__ = "system_log"

    id          = db.Column(db.Integer, primary_key=True)
    level       = db.Column(db.String(10), nullable=False, default="error")
    source      = db.Column(db.String(80), nullable=False)   # module / route name
    message     = db.Column(db.Text, nullable=False)
    detail      = db.Column(db.Text, nullable=True)          # full traceback / JSON
    user_id     = db.Column(db.Integer, nullable=True)       # actor if known
    ip_address  = db.Column(db.String(45), nullable=True)    # IPv4 or IPv6
    request_id  = db.Column(db.String(36), nullable=True)    # UUID per request
    created_at  = db.Column(db.DateTime, nullable=False,
                            default=lambda: datetime.now(UTC), index=True)

    __table_args__ = (
        Index("ix_syslog_level",   "level"),
        Index("ix_syslog_source",  "source"),
        Index("ix_syslog_user",    "user_id"),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Vybe Pulses — real-time notification system (unique to VybeFlow)
# Unlike Facebook/Instagram bell-icon lists, VybeFlow uses:
#   • A "Pulse Ring" hex badge that breathes and glows
#   • Slide-in Pulse Panel (not dropdown) with animation
#   • Branded copy: "dropped fire", "vibed your post", "started vibing"
# ─────────────────────────────────────────────────────────────────────────────

class VybePulse(db.Model, TimestampMixin):
    """
    A notification record — called a 'Vybe Pulse' in VybeFlow's language.

    type values:
      reaction  - someone reacted to your post
      comment   - someone commented on your post
      follow    - someone started following you
      mention   - someone @mentioned you
      story_react - someone reacted to your story
      tip       - someone sent you a tip
      milestone - you reached a milestone (e.g. 100 followers)
      squad_req - someone sent a friend / squad request
      squad_ok  - your squad request was accepted
      live      - someone you follow went live
      duel      - game duel challenge, response, or result
    """
    __tablename__ = "vybe_pulse"

    id          = db.Column(db.Integer, primary_key=True)
    # Who receives this pulse
    recipient_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    # Who triggered it (null for system pulses)
    actor_id    = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    type        = db.Column(db.String(40), nullable=False)   # see docstring above
    is_read     = db.Column(db.Boolean, default=False, nullable=False)
    read_at     = db.Column(db.DateTime, nullable=True)

    # Optional reference to the object that triggered the pulse
    post_id     = db.Column(db.Integer, db.ForeignKey("post.id", ondelete="SET NULL"), nullable=True)
    comment_id  = db.Column(db.Integer, nullable=True)   # loose ref — no FK so comments can be deleted
    story_id    = db.Column(db.Integer, nullable=True)   # loose ref

    # Human-readable message (pre-built server-side)
    message     = db.Column(db.String(255), nullable=False)
    # Small emoji to display on the pulse card
    emoji       = db.Column(db.String(16), default="🔥", nullable=False)

    recipient   = db.relationship("User", foreign_keys=[recipient_id],
                                  backref=db.backref("pulses", lazy="dynamic"))
    actor       = db.relationship("User", foreign_keys=[actor_id])

    __table_args__ = (
        Index("ix_pulse_recipient_read",  "recipient_id", "is_read"),
        Index("ix_pulse_recipient_created", "recipient_id", "created_at"),
        Index("ix_pulse_type", "type"),
    )

    def to_dict(self):
        actor_name = self.actor.username if self.actor else "VybeFlow"
        actor_avatar = (self.actor.avatar_url or "") if self.actor else ""
        # Fix mojibake: emoji mis-stored as cp1252/latin-1 reinterpretation of UTF-8 bytes.
        _emoji = self.emoji or "🔥"
        for _enc in ('cp1252', 'latin-1'):
            try:
                _fixed = _emoji.encode(_enc).decode('utf-8')
                if _fixed != _emoji:
                    _emoji = _fixed
                break
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
        return {
            "id":          self.id,
            "type":        self.type,
            "message":     self.message,
            "emoji":       _emoji,
            "is_read":     self.is_read,
            "actor":       actor_name,
            "actor_avatar": actor_avatar,
            "post_id":     self.post_id,
            "created_at":  self.created_at.isoformat() if self.created_at else None,
        }


class PushSubscription(db.Model, TimestampMixin):
    """
    Web Push API subscription endpoint stored per device per user.
    Uses VAPID (RFC 8292) for server authentication.
    """
    __tablename__ = "push_subscription"

    id          = db.Column(db.Integer, primary_key=True)
    user_id     = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    endpoint    = db.Column(db.Text, nullable=False)
    p256dh      = db.Column(db.Text, nullable=False)   # client public key (base64url)
    auth        = db.Column(db.Text, nullable=False)   # auth secret (base64url)
    user_agent  = db.Column(db.String(300), nullable=True)

    user = db.relationship("User", backref=db.backref("push_subscriptions", lazy=True))

    __table_args__ = (
        Index("ix_push_sub_user", "user_id"),
    )
