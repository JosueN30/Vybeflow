"""
VybeFlow Critical Features Models
==================================
Database schemas for:
1. E2E Encryption for Groups
2. Community-Driven Moderation
3. Transparent Shadowban Dashboard
4. Transparent Appeals Process
5. AI Scam Detection
"""

from datetime import UTC, datetime, timedelta
from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from __init__ import db


# ─────────────────────────────────────────────────────────────
# FEATURE 1: E2E ENCRYPTION FOR GROUPS
# ─────────────────────────────────────────────────────────────

class EncryptedGroup(db.Model):
    """
    Group chat with end-to-end encryption support.
    Uses Signal Protocol (double ratchet algorithm).
    """
    __tablename__ = "encrypted_group"
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    creator_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Encryption metadata
    encryption_enabled = db.Column(db.Boolean, default=True, nullable=False)
    encryption_algorithm = db.Column(db.String(64), default="Signal", nullable=False)
    group_session_key = db.Column(db.Text, nullable=True)  # Base64 encoded, rotated regularly
    key_rotation_interval = db.Column(db.Integer, default=86400, nullable=False)  # seconds
    last_key_rotation = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    
    # Metadata
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    avatar_url = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC), nullable=False)
    
    # Relationships
    members = db.relationship('EncryptedGroupMember', backref='group', cascade='all, delete-orphan')
    messages = db.relationship('EncryptedMessage', backref='group', cascade='all, delete-orphan')


class EncryptedGroupMember(db.Model):
    """Member of an encrypted group with their device keys."""
    __tablename__ = "encrypted_group_member"
    __table_args__ = (UniqueConstraint('group_id', 'user_id', name='_group_user_uc'),)
    
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('encrypted_group.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Member status
    role = db.Column(db.String(20), default="member", nullable=False)  # admin, moderator, member
    joined_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    
    # Per-device key exchange (Signal Protocol)
    device_identity_key = db.Column(db.Text, nullable=True)  # Base64 encoded public key
    session_keys = db.Column(db.Text, nullable=True)  # JSON of per-device session keys
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)


class EncryptedMessage(db.Model):
    """End-to-end encrypted message in a group."""
    __tablename__ = "encrypted_message"
    
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('encrypted_group.id'), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Content (encrypted)
    encrypted_content = db.Column(db.LargeBinary, nullable=False)  # Binary encrypted message
    content_type = db.Column(db.String(50), default="text", nullable=False)  # text, image, file
    
    # Encryption metadata
    message_key_version = db.Column(db.Integer, nullable=False)  # Which session key was used
    hmac_tag = db.Column(db.Text, nullable=True)  # Authentication tag
    nonce = db.Column(db.Text, nullable=True)  # Base64 encoded nonce
    
    # Metadata
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    
    # Audit
    read_by = db.Column(db.Text, nullable=True)  # JSON list of {user_id, read_at}


# ─────────────────────────────────────────────────────────────
# FEATURE 2: COMMUNITY-DRIVEN MODERATION
# ─────────────────────────────────────────────────────────────

class ModerationVote(db.Model):
    """
    Community voting on moderation decisions.
    Multiple members vote on flagged content.
    """
    __tablename__ = "moderation_vote"
    __table_args__ = (UniqueConstraint('case_id', 'voter_id', name='_case_voter_uc'),)
    
    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey('moderation_case.id'), nullable=False)
    voter_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Vote
    vote = db.Column(db.String(20), nullable=False)  # approve, reject, abstain
    reason = db.Column(db.Text, nullable=True)
    confidence = db.Column(db.Integer, nullable=True)  # 1-10 how confident
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)


class CommunityModerator(db.Model):
    """Elected community moderators (voted in by users)."""
    __tablename__ = "community_moderator"
    __table_args__ = (UniqueConstraint('user_id', 'community_id', name='_user_community_uc'),)
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    community_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # For subgroups
    
    # Tenure
    elected_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    term_expires = db.Column(db.DateTime, nullable=True)  # 90 days
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    
    # Stats
    cases_handled = db.Column(db.Integer, default=0, nullable=False)
    appeals_overturned = db.Column(db.Integer, default=0, nullable=False)  # Track bias
    community_trust_rating = db.Column(db.Float, default=5.0, nullable=False)  # 0-10
    
    removed_at = db.Column(db.DateTime, nullable=True)  # When removed from office


class ModerationCase(db.Model):
    """Flagged content case for community voting."""
    __tablename__ = "moderation_case"
    
    id = db.Column(db.Integer, primary_key=True)
    content_type = db.Column(db.String(50), nullable=False)  # post, comment, message, profile
    content_id = db.Column(db.Integer, nullable=False)  # ID of flagged post/comment/etc
    
    # Who flagged it
    flagged_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    reason = db.Column(db.String(255), nullable=False)  # hate speech, spam, explicit, etc
    description = db.Column(db.Text, nullable=True)
    
    # Status
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, voting, approved, rejected, appealed
    assigned_to_id = db.Column(db.Integer, db.ForeignKey('community_moderator.id'), nullable=True)
    
    # Voting results
    total_votes = db.Column(db.Integer, default=0, nullable=False)
    approve_votes = db.Column(db.Integer, default=0, nullable=False)
    reject_votes = db.Column(db.Integer, default=0, nullable=False)
    required_votes = db.Column(db.Integer, default=5, nullable=False)  # How many needed to decide
    
    # Decision
    final_decision = db.Column(db.String(20), nullable=True)  # approved, rejected
    decision_reason = db.Column(db.Text, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    
    # Audit
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    voting_deadline = db.Column(db.DateTime, nullable=False)  # 72 hours to vote
    
    votes = db.relationship('ModerationVote', backref='case', cascade='all, delete-orphan')


# ─────────────────────────────────────────────────────────────
# FEATURE 3: TRANSPARENT SHADOWBAN DASHBOARD
# ─────────────────────────────────────────────────────────────

class ReachMetrics(db.Model):
    """Track post reach and visibility for shadow ban transparency."""
    __tablename__ = "reach_metrics"
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    post_id = db.Column(db.Integer, nullable=True)  # NULL = aggregate account metrics
    
    # Visibility
    potential_reach = db.Column(db.Integer, default=0, nullable=False)  # Max possible views
    actual_reach = db.Column(db.Integer, default=0, nullable=False)  # Actual views
    reach_percentage = db.Column(db.Float, default=0.0, nullable=False)  # actual/potential
    
    # Distribution
    feed_impressions = db.Column(db.Integer, default=0, nullable=False)
    explore_impressions = db.Column(db.Integer, default=0, nullable=False)
    hashtag_impressions = db.Column(db.Integer, default=0, nullable=False)
    direct_share_impressions = db.Column(db.Integer, default=0, nullable=False)
    
    # Engagement
    likes = db.Column(db.Integer, default=0, nullable=False)
    comments = db.Column(db.Integer, default=0, nullable=False)
    shares = db.Column(db.Integer, default=0, nullable=False)
    engagement_rate = db.Column(db.Float, default=0.0, nullable=False)
    
    # Shadow ban detection
    is_shadowbanned = db.Column(db.Boolean, default=False, nullable=False)
    shadowban_reason = db.Column(db.String(255), nullable=True)  # Why
    shadowban_confidence = db.Column(db.Float, nullable=True)  # 0-100 certainty
    
    # Timeline
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    period_start = db.Column(db.DateTime, nullable=False)  # Start of measurement period
    period_end = db.Column(db.DateTime, nullable=False)  # End of measurement period


class ShadowbanAppeal(db.Model):
    """Appeal against detected shadow ban."""
    __tablename__ = "shadowban_appeal"
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Appeal details
    reason = db.Column(db.Text, nullable=False)
    supporting_evidence = db.Column(db.Text, nullable=True)  # JSON of evidence
    
    # Status
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, approved, rejected
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # Admin/mod who reviewed
    
    # Outcome
    decision = db.Column(db.Text, nullable=True)
    reversed = db.Column(db.Boolean, default=False, nullable=False)  # If shadow ban was lifted
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)


# ─────────────────────────────────────────────────────────────
# FEATURE 4: TRANSPARENT APPEALS PROCESS
# ─────────────────────────────────────────────────────────────

class ContentAppeal(db.Model):
    """Formal appeal against content action (deletion, suspension, strike)."""
    __tablename__ = "content_appeal"
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # What's being appealed
    action_type = db.Column(db.String(50), nullable=False)  # post_deleted, account_suspended, strike, shadowban
    action_date = db.Column(db.DateTime, nullable=False)  # When action was taken
    original_reason = db.Column(db.Text, nullable=False)  # Why action was taken
    
    # Appeal
    appeal_reason = db.Column(db.Text, nullable=False)  # User's explanation
    supporting_links = db.Column(db.Text, nullable=True)  # JSON of evidence URLs
    appeal_priority = db.Column(db.String(20), default="normal", nullable=False)  # urgent, normal
    
    # Review process
    status = db.Column(db.String(20), default="pending", nullable=False)  # pending, assigned, reviewing, decided
    assigned_to_id = db.Column(db.Integer, db.ForeignKey('community_moderator.id'), nullable=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    
    # Decision
    decision = db.Column(db.String(20), nullable=True)  # upheld, overturned, partially_overturned
    decision_reason = db.Column(db.Text, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey('community_moderator.id'), nullable=True)
    
    # Transparency
    is_public = db.Column(db.Boolean, default=True, nullable=False)  # User opted in to publish appeal
    public_decision = db.Column(db.Text, nullable=True)  # Anonymized public record
    
    # SLA
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    deadline = db.Column(db.DateTime, nullable=False)  # 14 days to decide
    
    # Follow-up
    follow_up_appeal = db.Column(db.Integer, db.ForeignKey('content_appeal.id'), nullable=True)  # Can appeal again


class AppealReview(db.Model):
    """Detailed review step during appeal process."""
    __tablename__ = "appeal_review"
    
    id = db.Column(db.Integer, primary_key=True)
    appeal_id = db.Column(db.Integer, db.ForeignKey('content_appeal.id'), nullable=False)
    reviewer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Review
    step_number = db.Column(db.Integer, nullable=False)  # 1st review, 2nd review, etc
    findings = db.Column(db.Text, nullable=True)
    recommendation = db.Column(db.String(20), nullable=True)  # uphold, overturn, escalate
    
    # Audit
    reviewed_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    time_spent_minutes = db.Column(db.Integer, nullable=True)


# ─────────────────────────────────────────────────────────────
# FEATURE 5: AI SCAM DETECTION
# ─────────────────────────────────────────────────────────────

class ScamDetectionResult(db.Model):
    """AI analysis of content for scam/fraud patterns."""
    __tablename__ = "scam_detection_result"
    
    id = db.Column(db.Integer, primary_key=True)
    
    # Content being analyzed
    content_type = db.Column(db.String(50), nullable=False)  # post, comment, message, profile
    content_id = db.Column(db.Integer, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Detection
    is_scam = db.Column(db.Boolean, default=False, nullable=False)
    scam_confidence = db.Column(db.Float, nullable=False)  # 0-100
    scam_type = db.Column(db.String(100), nullable=True)  # phishing, rug_pull, fake_giveaway, investment_fraud, etc
    
    # Red flags detected (JSON)
    red_flags = db.Column(db.Text, nullable=True)  # ["urgency_language", "too_good_to_be_true", "requests_crypto_wallet"]
    
    # Pattern analysis
    similar_scams_found = db.Column(db.Integer, default=0, nullable=False)  # Count of similar patterns
    known_scammer_links = db.Column(db.Text, nullable=True)  # Links to known scam networks
    
    # Action
    action_taken = db.Column(db.String(50), default="flagged", nullable=False)  # flagged, limited_reach, hidden, removed
    hidden = db.Column(db.Boolean, default=False, nullable=False)  # Hidden from feed
    limited_reach = db.Column(db.Boolean, default=False, nullable=False)  # Reduced reach
    
    # User notification
    notified_user = db.Column(db.Boolean, default=True, nullable=False)
    notification_timestamp = db.Column(db.DateTime, nullable=True)
    user_acknowledged = db.Column(db.Boolean, default=False, nullable=False)
    
    # Audit
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    reviewed_by_human = db.Column(db.Boolean, default=False, nullable=False)
    human_verdict = db.Column(db.String(20), nullable=True)  # confirmed, false_alarm


class ScamNetwork(db.Model):
    """Known scam networks/actors for cross-platform tracking."""
    __tablename__ = "scam_network"
    
    id = db.Column(db.Integer, primary_key=True)
    
    # Identification
    name = db.Column(db.String(255), nullable=False)  # "Fake Luna Airdrop Ring", etc
    description = db.Column(db.Text, nullable=True)
    network_type = db.Column(db.String(50), nullable=False)  # phishing_ring, rug_pull_group, etc
    
    # Indicators
    common_patterns = db.Column(db.Text, nullable=True)  # JSON of pattern keywords
    known_wallets = db.Column(db.Text, nullable=True)  # JSON of known crypto addresses
    known_links = db.Column(db.Text, nullable=True)  # JSON of shortened URLs
    known_emails = db.Column(db.Text, nullable=True)  # JSON
    
    # Severity
    threat_level = db.Column(db.String(20), default="medium", nullable=False)  # low, medium, high, critical
    estimated_victims = db.Column(db.Integer, nullable=True)
    estimated_damage = db.Column(db.String(100), nullable=True)  # "$500k-1M"
    
    # Tracking
    discovered_date = db.Column(db.DateTime, nullable=False)
    last_seen = db.Column(db.DateTime, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)


class UserScamReport(db.Model):
    """User reports potential scam (crowdsourced verification)."""
    __tablename__ = "user_scam_report"
    
    id = db.Column(db.Integer, primary_key=True)
    reporter_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # What's being reported
    content_type = db.Column(db.String(50), nullable=False)  # post, profile, link
    content_id = db.Column(db.Integer, nullable=False)
    reported_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    
    # Report
    report_type = db.Column(db.String(50), nullable=False)  # fake_verification, fake_giveaway, phishing_link, etc
    description = db.Column(db.Text, nullable=False)
    evidence_urls = db.Column(db.Text, nullable=True)  # JSON of URLs
    
    # Status
    status = db.Column(db.String(20), default="unreviewed", nullable=False)  # unreviewed, under_investigation, confirmed, dismissed
    review_count = db.Column(db.Integer, default=0, nullable=False)
    confirmation_count = db.Column(db.Integer, default=0, nullable=False)  # How many others confirmed
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)
