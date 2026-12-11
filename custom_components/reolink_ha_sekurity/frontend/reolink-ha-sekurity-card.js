/**
 * Reolink HA Sekurity — Lovelace Card
 *
 * Compact event timeline with real-time WebSocket updates,
 * fast SQLite-backed filtering, live multi-camera grid, and segment playback.
 */

const CARD_VERSION = "0.3.2";

class ReolinkHaSekurityCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._config = {};
    this._events = [];
    this._totalEvents = 0;
    this._activeEvents = {};
    this._cameras = [];
    this._cameraEntities = {};
    this._selectedCamera = "all";
    this._selectedFilter = "security";
    this._selectedTypes = new Set();
    this._datePreset = "all"; // all | today | yesterday | 7d | custom
    this._customDate = "";
    this._viewMode = "events"; // events | live_grid
    this._playbackRate = 1;
    this._expandedEventId = null;
    this._lastProcessedDeepLink = null;
    this._refreshInterval = null;
    this._unsubWsEvents = null;
    this._wsDebounceTimer = null;
    this._fetchSeq = 0;
    this._isLoading = false;
    this._loadingDetailFor = null;
    this._detailCache = {};
    this._limit = 25;
    this._offset = 0;
  }

  _updateUrlParam(eventId) {
    try {
      const url = new URL(window.location.href);
      if (eventId) {
        url.searchParams.set("event_id", eventId);
      } else {
        url.searchParams.delete("event_id");
      }
      window.history.replaceState(null, "", url.toString());
    } catch (_) {
      // Ignore if URL manipulation fails in restricted environments
    }
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._initialized) {
      this._initialized = true;
      this._checkDeepLink();
      if (!this._expandedEventId) {
        this._fetchEvents();
      }
      this._startAutoRefresh();
      this._subscribeWsEvents();
    }
    this._updateAlarmStates();
  }

  setConfig(config) {
    this._config = config;
  }

  static getConfigElement() {
    return document.createElement("div");
  }

  static getStubConfig() {
    return {};
  }

  connectedCallback() {
    this._render();
    this._checkDeepLink();
    if (this._hass && !this._unsubWsEvents) {
      this._subscribeWsEvents();
    }

    this._onLocationChange = () => this._checkDeepLink();
    window.addEventListener("location-changed", this._onLocationChange);
    window.addEventListener("popstate", this._onLocationChange);
  }

  disconnectedCallback() {
    if (this._refreshInterval) {
      clearInterval(this._refreshInterval);
      this._refreshInterval = null;
    }
    if (this._wsDebounceTimer) {
      clearTimeout(this._wsDebounceTimer);
      this._wsDebounceTimer = null;
    }
    if (this._unsubWsEvents) {
      Promise.resolve(this._unsubWsEvents)
        .then((unsub) => {
          if (typeof unsub === "function") unsub();
        })
        .catch(() => {});
      this._unsubWsEvents = null;
    }
    if (this._onLocationChange) {
      window.removeEventListener("location-changed", this._onLocationChange);
      window.removeEventListener("popstate", this._onLocationChange);
    }
  }

  // --- Real-time WebSocket subscription ---

  _subscribeWsEvents() {
    if (!this._hass || !this._hass.connection || this._unsubWsEvents) return;
    try {
      this._unsubWsEvents = this._hass.connection.subscribeEvents(
        () => this._scheduleRealtimeRefresh(),
        "reolink_ha_sekurity_event_updated"
      );
    } catch (e) {
      console.debug("Failed to subscribe to reolink_ha_sekurity_event_updated:", e);
    }
  }

  _scheduleRealtimeRefresh() {
    if (this._wsDebounceTimer) {
      clearTimeout(this._wsDebounceTimer);
    }
    this._wsDebounceTimer = setTimeout(() => {
      this._wsDebounceTimer = null;
      this._offset = 0;
      this._fetchEvents(false);
    }, 400);
  }

  // --- Date & query helpers ---

  _formatLocalDate(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  _buildQueryParams(offset) {
    const params = new URLSearchParams({
      camera: this._selectedCamera,
      filter: this._selectedFilter,
      limit: String(this._limit),
      offset: String(offset),
    });

    if (this._selectedTypes.size > 0) {
      params.set("types", Array.from(this._selectedTypes).join(","));
    }

    const now = new Date();
    if (this._datePreset === "today") {
      const today = this._formatLocalDate(now);
      params.set("date_from", today);
      params.set("date_to", today);
    } else if (this._datePreset === "yesterday") {
      const yest = new Date(now);
      yest.setDate(now.getDate() - 1);
      const yStr = this._formatLocalDate(yest);
      params.set("date_from", yStr);
      params.set("date_to", yStr);
    } else if (this._datePreset === "7d") {
      const weekAgo = new Date(now);
      weekAgo.setDate(now.getDate() - 6);
      params.set("date_from", this._formatLocalDate(weekAgo));
      params.set("date_to", this._formatLocalDate(now));
    } else if (this._datePreset === "custom" && this._customDate) {
      params.set("date_from", this._customDate);
      params.set("date_to", this._customDate);
    }

    return params;
  }

  // --- Data fetching ---

  async _fetchEvents(forceRender = false) {
    if (!this._hass) return;
    const seq = ++this._fetchSeq;
    try {
      const params = this._buildQueryParams(this._offset);
      const resp = await this._hass.callApi(
        "GET",
        `reolink_ha_sekurity/events?${params}`
      );
      if (seq !== this._fetchSeq) {
        return; // Discard stale out-of-order response
      }
      this._isLoading = false;
      this._events = resp.events || [];
      this._totalEvents = typeof resp.total === "number" ? resp.total : this._events.length;
      this._activeEvents = resp.active_events || {};
      this._cameras = resp.cameras || [];
      this._cameraEntities = resp.camera_entities || {};

      // Do not re-render while an event is expanded unless forceRender is true
      if (!this._expandedEventId || forceRender) {
        this._render();
      }
    } catch (e) {
      if (seq !== this._fetchSeq) return;
      this._isLoading = false;
      if (e.name === "AbortError" || e.message?.includes("AbortError")) {
        console.debug("Fetch events aborted (likely due to rapid navigation)");
        return;
      }
      console.error("Failed to fetch events:", e);
    }
  }

  async _fetchMoreEvents() {
    if (!this._hass) return;
    const seq = this._fetchSeq;
    try {
      const params = this._buildQueryParams(this._offset);
      const resp = await this._hass.callApi(
        "GET",
        `reolink_ha_sekurity/events?${params}`
      );
      if (seq !== this._fetchSeq) {
        return; // Filter/camera changed while paginating
      }
      const newEvents = resp.events || [];
      this._totalEvents = typeof resp.total === "number" ? resp.total : this._events.length + newEvents.length;
      const existingIds = new Set(this._events.map((ev) => ev.event_id));
      for (const ev of newEvents) {
        if (!existingIds.has(ev.event_id)) {
          this._events.push(ev);
        }
      }
      this._render();
    } catch (e) {
      console.error("Failed to fetch more events:", e);
    }
  }

  async _fetchEventDetail(eventId) {
    if (!this._hass) return null;
    try {
      const resp = await this._hass.callApi(
        "GET",
        `reolink_ha_sekurity/event/${eventId}`
      );
      return resp;
    } catch (e) {
      if (e.name === "AbortError" || e.message?.includes("AbortError")) {
        return null;
      }
      console.error("Failed to fetch event detail:", e);
      return null;
    }
  }

  _startAutoRefresh() {
    // Fallback poll every 120s; primary updates come via WebSocket events
    this._refreshInterval = setInterval(() => this._fetchEvents(), 120000);
  }

  _checkDeepLink() {
    const params = new URLSearchParams(window.location.search);
    const eventId = params.get("event_id");
    if (eventId && this._lastProcessedDeepLink !== eventId) {
      this._lastProcessedDeepLink = eventId;
      if (this._expandedEventId !== eventId) {
        this._expandedEventId = eventId;
        this._viewMode = "events";
        const parts = eventId.split("_");
        if (parts.length >= 3) {
          this._selectedCamera = parts.slice(2).join("_");
        }
        this._selectedFilter = "all"; // Ensure we can see the deep-linked event
        this._selectedTypes.clear();
        this._datePreset = "all";
        this._offset = 0;
        this._fetchEvents(true); // Force render for deep links
      }
    }
  }

  _applyFilterChange() {
    this._expandedEventId = null;
    this._lastProcessedDeepLink = null;
    this._updateUrlParam(null);
    this._offset = 0;
    this._isLoading = true;
    this._render();
    this._fetchEvents(true);
  }

  // --- Alarm state ---

  _updateAlarmStates() {
    if (!this._hass) return;
    const oldFull = this._fullAlarmOn;
    const oldNight = this._nightAlarmOn;

    const fullAlarm = this._hass.states["switch.reolink_ha_sekurity_full_alarm"];
    const nightAlarm = this._hass.states["switch.reolink_ha_sekurity_night_alarm"];
    this._fullAlarmOn = fullAlarm && fullAlarm.state === "on";
    this._nightAlarmOn = nightAlarm && nightAlarm.state === "on";

    if (oldFull !== this._fullAlarmOn || oldNight !== this._nightAlarmOn) {
      this._render();
    }
  }

  async _toggleAlarm(entityId) {
    if (!this._hass) return;
    await this._hass.callService("switch", "toggle", {
      entity_id: entityId,
    });
  }

  // --- Event actions (Pin / Delete) ---

  async _togglePinEvent(eventId) {
    if (!this._hass) return;
    try {
      const resp = await this._hass.callApi(
        "POST",
        `reolink_ha_sekurity/event/${eventId}/pin`,
        {}
      );
      const ev = this._events.find((e) => e.event_id === eventId);
      if (ev) ev.pinned = !!resp.pinned;
      if (this._detailCache[eventId]?.metadata) {
        this._detailCache[eventId].metadata.pinned = !!resp.pinned;
      }
      this._render();
    } catch (e) {
      console.error("Failed to toggle pin:", e);
    }
  }

  async _deleteEvent(eventId) {
    if (!this._hass) return;
    try {
      await this._hass.callApi(
        "DELETE",
        `reolink_ha_sekurity/event/${eventId}`
      );
      delete this._detailCache[eventId];
      this._events = this._events.filter((e) => e.event_id !== eventId);
      this._totalEvents = Math.max(0, this._totalEvents - 1);
      if (this._expandedEventId === eventId) {
        this._expandedEventId = null;
        this._updateUrlParam(null);
      }
      this._render();
    } catch (e) {
      console.error("Failed to delete event:", e);
    }
  }

  // --- Rendering ---

  _render() {
    const prevList = this.shadowRoot.querySelector(".events-list");
    const savedScrollTop = prevList ? prevList.scrollTop : null;

    const style = `
      :host {
        --card-bg: var(--ha-card-background, var(--card-background-color, #1c1c1e));
        --text-primary: var(--primary-text-color, #e5e5e7);
        --text-secondary: var(--secondary-text-color, #8e8e93);
        --accent: var(--primary-color, #0a84ff);
        --danger: #ff453a;
        --success: #30d158;
        --warning: #ff9f0a;
        --surface: var(--ha-card-background, rgba(255,255,255,0.06));
        --border: rgba(255,255,255,0.1);
        --radius: 12px;
      }
      * { box-sizing: border-box; margin: 0; padding: 0; }
      .card {
        background: var(--card-bg);
        border-radius: var(--radius);
        overflow: hidden;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
        color: var(--text-primary);
      }
      .header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
        padding: 14px 16px;
        border-bottom: 1px solid var(--border);
      }
      .header h2 {
        font-size: 16px;
        font-weight: 600;
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .header-controls {
        display: flex;
        align-items: center;
        gap: 8px;
        flex-wrap: wrap;
      }
      .alarm-toggles {
        display: flex;
        gap: 6px;
      }
      .alarm-btn, .mode-btn {
        display: flex;
        align-items: center;
        gap: 4px;
        padding: 4px 10px;
        border-radius: 16px;
        border: 1px solid var(--border);
        background: transparent;
        color: var(--text-secondary);
        font-size: 11px;
        font-weight: 500;
        cursor: pointer;
        transition: all 0.2s ease;
      }
      .mode-btn.active {
        background: var(--accent);
        border-color: var(--accent);
        color: white;
      }
      .alarm-btn.active {
        background: var(--danger);
        border-color: var(--danger);
        color: white;
      }
      .alarm-btn .dot {
        width: 6px; height: 6px;
        border-radius: 50%;
        background: var(--text-secondary);
      }
      .alarm-btn.active .dot {
        background: white;
        animation: pulse 2s infinite;
      }
      @keyframes pulse {
        0%, 100% { opacity: 1; }
        50% { opacity: 0.4; }
      }
      .camera-row {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
        padding: 8px 16px;
        border-bottom: 1px solid var(--border);
      }
      .filter-toolbar {
        display: flex;
        flex-wrap: wrap;
        justify-content: space-between;
        align-items: center;
        gap: 8px;
        padding: 8px 16px;
        border-bottom: 1px solid var(--border);
        background: rgba(255,255,255,0.02);
      }
      .filter-group {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 5px;
      }
      .camera-tab {
        padding: 4px 10px;
        border-radius: 14px;
        border: 1px solid transparent;
        background: transparent;
        color: var(--text-secondary);
        font-size: 12px;
        cursor: pointer;
        white-space: nowrap;
        transition: all 0.15s ease;
      }
      .camera-tab:hover {
        background: rgba(255,255,255,0.06);
      }
      .camera-tab.active {
        background: var(--accent);
        color: white;
      }
      .chip-btn {
        padding: 3px 8px;
        border-radius: 10px;
        border: 1px solid var(--border);
        background: transparent;
        color: var(--text-secondary);
        font-size: 11px;
        cursor: pointer;
        transition: all 0.15s ease;
      }
      .chip-btn.active {
        background: rgba(10, 132, 255, 0.22);
        border-color: var(--accent);
        color: var(--text-primary);
      }
      .date-input {
        background: rgba(255,255,255,0.06);
        border: 1px solid var(--border);
        color: var(--text-primary);
        border-radius: 8px;
        padding: 2px 6px;
        font-size: 11px;
      }
      .loading-bar {
        height: 2px;
        width: 100%;
        background: linear-gradient(90deg, transparent, var(--accent), transparent);
        animation: loading-slide 1s infinite linear;
      }
      @keyframes loading-slide {
        0% { transform: translateX(-100%); }
        100% { transform: translateX(100%); }
      }
      .events-list {
        max-height: 600px;
        overflow-y: auto;
      }
      .event-row {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 10px 16px;
        border-bottom: 1px solid var(--border);
        cursor: pointer;
        transition: background 0.15s ease;
      }
      .event-row:hover { background: rgba(255,255,255,0.04); }
      .event-row.active-event {
        border-left: 3px solid var(--danger);
      }
      .event-row.expanded {
        background: rgba(255,255,255,0.04);
        border-bottom: none;
      }
      .event-thumb {
        width: 56px; height: 38px;
        border-radius: 6px;
        background: var(--surface);
        object-fit: cover;
        flex-shrink: 0;
      }
      .event-thumb-placeholder {
        width: 56px; height: 38px;
        border-radius: 6px;
        background: var(--surface);
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 18px;
        flex-shrink: 0;
      }
      .event-info {
        flex: 1;
        min-width: 0;
      }
      .event-info .type {
        font-size: 13px;
        font-weight: 500;
        display: flex;
        align-items: center;
        gap: 6px;
      }
      .event-info .camera-name {
        font-size: 11px;
        color: var(--text-secondary);
      }
      .event-badge {
        font-size: 10px;
        padding: 2px 6px;
        border-radius: 8px;
        font-weight: 600;
        text-transform: uppercase;
      }
      .badge-person { background: rgba(255,69,58,0.2); color: var(--danger); }
      .badge-vehicle { background: rgba(0,132,255,0.2); color: var(--accent); }
      .badge-visitor { background: rgba(255,159,10,0.2); color: var(--warning); }
      .badge-motion { background: rgba(142,142,147,0.2); color: var(--text-secondary); }
      .badge-animal { background: rgba(48,209,88,0.2); color: var(--success); }
      .badge-pet { background: rgba(48,209,88,0.2); color: var(--success); }
      .badge-live {
        background: var(--danger);
        color: white;
        animation: pulse 2s infinite;
      }
      .event-time {
        font-size: 11px;
        color: var(--text-secondary);
        text-align: right;
        flex-shrink: 0;
      }
      .event-detail {
        padding: 12px 16px;
        border-bottom: 1px solid var(--border);
        background: rgba(255,255,255,0.02);
      }
      .media-grid {
        display: grid;
        grid-template-columns: 1fr;
        gap: 8px;
        margin-bottom: 8px;
      }
      @media (min-width: 600px) {
        .media-grid {
          grid-template-columns: 1fr 1fr;
        }
      }
      .live-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
        gap: 10px;
        padding: 12px 16px;
      }
      .media-panel {
        position: relative;
        min-width: 0;
      }
      .media-panel-label {
        font-size: 10px;
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.5px;
        color: var(--text-secondary);
        margin-bottom: 4px;
      }
      .media-panel-label.live-label {
        color: var(--danger);
      }
      .live-feed {
        width: 100%;
        border-radius: 8px;
        background: #000;
        display: block;
        max-height: 300px;
        object-fit: contain;
      }
      .video-player-container {
        position: relative;
        width: 100%;
        border-radius: 8px;
        overflow: hidden;
        background: #000;
        max-height: 300px;
      }
      .video-player-container video {
        width: 100%;
        display: block;
        max-height: 300px;
        background: #000;
      }
      .video-player-container video.hidden-preload {
        position: absolute;
        top: 0; left: 0;
        width: 100%; height: 100%;
        opacity: 0;
        pointer-events: none;
        z-index: 0;
      }
      .video-player-container video.active-player {
        position: relative;
        z-index: 1;
      }
      .timeline-bar {
        position: relative;
        width: 100%;
        height: 24px;
        background: rgba(255,255,255,0.08);
        border-radius: 12px;
        margin: 8px 0;
        cursor: pointer;
        overflow: hidden;
        touch-action: none;
        user-select: none;
        -webkit-user-select: none;
      }
      .timeline-progress {
        height: 100%;
        background: var(--accent);
        border-radius: 12px;
        transition: width 0.1s linear;
        min-width: 2px;
        pointer-events: none;
      }
      .timeline-handle {
        position: absolute;
        top: 50%;
        transform: translate(-50%, -50%);
        width: 16px;
        height: 16px;
        background: #ffffff;
        border: 2px solid var(--accent);
        border-radius: 50%;
        box-shadow: 0 2px 4px rgba(0,0,0,0.4);
        pointer-events: none;
        transition: left 0.1s linear;
        z-index: 2;
      }
      .timeline-tick {
        position: absolute;
        top: 0;
        width: 1px;
        height: 100%;
        background: rgba(255,255,255,0.15);
        pointer-events: none;
      }
      .timeline-info {
        display: flex;
        justify-content: space-between;
        align-items: center;
        font-size: 10px;
        color: var(--text-secondary);
        padding: 0 2px;
      }
      .timeline-info .segment-indicator {
        opacity: 0.6;
      }
      .player-controls-row {
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
        margin-top: 8px;
      }
      .speed-group, .action-group {
        display: flex;
        gap: 4px;
        flex-wrap: wrap;
      }
      .speed-btn, .action-btn {
        padding: 3px 8px;
        border-radius: 8px;
        border: 1px solid var(--border);
        background: rgba(255,255,255,0.04);
        color: var(--text-primary);
        font-size: 11px;
        cursor: pointer;
        text-decoration: none;
      }
      .speed-btn.active {
        background: var(--accent);
        border-color: var(--accent);
        color: white;
      }
      .action-btn.pinned {
        border-color: var(--warning);
        color: var(--warning);
      }
      .action-btn.danger {
        border-color: rgba(255,69,58,0.4);
        color: var(--danger);
      }
      .recording-pulse {
        display: inline-block;
        width: 6px; height: 6px;
        border-radius: 50%;
        background: var(--warning);
        animation: pulse 2s infinite;
        margin-left: 4px;
        vertical-align: middle;
      }
      .load-more {
        display: block;
        width: 100%;
        padding: 12px;
        border: none;
        background: transparent;
        color: var(--accent);
        font-size: 13px;
        cursor: pointer;
      }
      .load-more:hover { text-decoration: underline; }
      .empty-state {
        padding: 28px 16px;
        text-align: center;
        color: var(--text-secondary);
        font-size: 13px;
      }
      .media-missing-box {
        padding: 16px;
        border-radius: 8px;
        border: 1px dashed var(--border);
        text-align: center;
        color: var(--text-secondary);
        font-size: 12px;
        margin-bottom: 8px;
      }
      .detail-meta {
        font-size: 11px;
        color: var(--text-secondary);
        margin-top: 6px;
      }
    `;

    const eventTypeIcon = (type) => {
      const icons = { person: "🚶", vehicle: "🚗", visitor: "🔔", motion: "👁", animal: "🦌", pet: "🐾" };
      return icons[type] || "👁";
    };

    const eventTypeBadgeClass = (type) => `badge-${type}`;

    const relativeTime = (isoStr) => {
      if (!isoStr) return "";
      const now = Date.now();
      const then = new Date(isoStr).getTime();
      const diffSec = Math.floor((now - then) / 1000);
      if (diffSec < 60) return "just now";
      if (diffSec < 3600) return `${Math.floor(diffSec / 60)} min ago`;
      if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} hr ago`;
      return `${Math.floor(diffSec / 86400)} days ago`;
    };

    // Camera tabs
    const cameraTabs = ["all", ...this._cameras]
      .map(
        (c) => `<button class="camera-tab ${this._selectedCamera === c ? "active" : ""}"
                  data-camera="${c}">${c === "all" ? "All Cameras" : c.replace(/_/g, " ")}</button>`
      )
      .join("");

    // Preset filter tabs
    const filterTabs = `
      <button class="camera-tab ${this._selectedFilter === "security" && this._selectedTypes.size === 0 ? "active" : ""}" data-filter="security">Security</button>
      <button class="camera-tab ${this._selectedFilter === "all" && this._selectedTypes.size === 0 ? "active" : ""}" data-filter="all">All</button>
      <button class="camera-tab ${this._selectedFilter === "pinned" ? "active" : ""}" data-filter="pinned">📌 Pinned</button>
    `;

    // Multi-select type chips
    const typeOptions = ["person", "vehicle", "visitor", "animal", "pet", "motion"];
    const typeChips = typeOptions
      .map(
        (t) => `<button class="chip-btn ${this._selectedTypes.has(t) ? "active" : ""}" data-type="${t}">${eventTypeIcon(t)} ${t}</button>`
      )
      .join("");

    // Date presets
    const datePresets = [
      { id: "all", label: "Any date" },
      { id: "today", label: "Today" },
      { id: "yesterday", label: "Yesterday" },
      { id: "7d", label: "7d" },
    ]
      .map(
        (p) => `<button class="chip-btn ${this._datePreset === p.id ? "active" : ""}" data-date-preset="${p.id}">${p.label}</button>`
      )
      .join("");

    let bodyHtml = "";
    if (this._viewMode === "live_grid") {
      const entries = Object.entries(this._cameraEntities);
      if (entries.length === 0) {
        bodyHtml = `<div class="empty-state">No cameras configured</div>`;
      } else {
        bodyHtml = `<div class="live-grid">${entries
          .map(
            ([camName, entityId]) => `
            <div class="media-panel">
              <div class="media-panel-label live-label">🔴 ${camName.replace(/_/g, " ")}</div>
              <ha-camera-stream class="live-feed" data-live-entity="${entityId}" allow-exoplayer="true" muted="true"></ha-camera-stream>
            </div>`
          )
          .join("")}</div>`;
      }
    } else {
      let eventsHtml = "";
      if (this._events.length === 0) {
        eventsHtml = `<div class="empty-state">${this._isLoading ? "Loading events..." : "No events match current filters"}</div>`;
      } else {
        for (const ev of this._events) {
          const isActive = Object.values(this._activeEvents).some(
            (a) => a.event_id === ev.event_id
          );
          const isExpanded = this._expandedEventId === ev.event_id;
          const thumbSrc = ev.thumbnail_url || ev.snapshot_url;
          const thumbHtml = thumbSrc
            ? `<img class="event-thumb"
                 src="${thumbSrc}"
                 alt="" loading="lazy" onerror="this.style.display='none'">`
            : `<div class="event-thumb-placeholder">${eventTypeIcon(ev.event_type)}</div>`;

          eventsHtml += `
            <div class="event-row ${isActive ? "active-event" : ""} ${isExpanded ? "expanded" : ""}"
                 data-event-id="${ev.event_id}">
              ${thumbHtml}
              <div class="event-info">
                <div class="type">
                  <span>${eventTypeIcon(ev.event_type)} ${(ev.event_type || "motion").replace(/^\w/, (c) => c.toUpperCase())}</span>
                  ${ev.pinned ? '<span title="Pinned">📌</span>' : ""}
                </div>
                <div class="camera-name">${(ev.camera || "").replace(/_/g, " ")}</div>
              </div>
              ${isActive ? '<span class="event-badge badge-live">LIVE</span>' : ""}
              <span class="event-badge ${eventTypeBadgeClass(ev.event_type)}">${ev.event_type || "motion"}</span>
              <div class="event-time">${relativeTime(ev.started_at)}</div>
            </div>
            ${isExpanded ? `<div class="event-detail" id="detail-${ev.event_id}"><div class="empty-state">Loading...</div></div>` : ""}
          `;
        }
      }

      const hasMore = this._events.length < this._totalEvents;
      bodyHtml = `
        <div class="camera-row">${cameraTabs}</div>
        <div class="filter-toolbar">
          <div class="filter-group">${filterTabs}</div>
          <div class="filter-group">${typeChips}</div>
          <div class="filter-group">
            ${datePresets}
            <input type="date" class="date-input" id="custom-date-input" value="${this._customDate}">
          </div>
        </div>
        ${this._isLoading ? '<div class="loading-bar"></div>' : ""}
        <div class="events-list">${eventsHtml}</div>
        ${hasMore ? `<button class="load-more">Load more (${this._events.length} / ${this._totalEvents})</button>` : ""}
      `;
    }

    this.shadowRoot.innerHTML = `
      <style>${style}</style>
      <ha-card>
        <div class="card">
          <div class="header">
            <h2>🔒 Reolink HA Sekurity</h2>
            <div class="header-controls">
              <button class="mode-btn ${this._viewMode === "live_grid" ? "active" : ""}" id="toggle-live-grid">
                ${this._viewMode === "live_grid" ? "📋 Events" : "📺 Live Grid"}
              </button>
              <div class="alarm-toggles">
                <button class="alarm-btn ${this._fullAlarmOn ? "active" : ""}" id="toggle-full">
                  <span class="dot"></span>Full
                </button>
                <button class="alarm-btn ${this._nightAlarmOn ? "active" : ""}" id="toggle-night">
                  <span class="dot"></span>Night
                </button>
              </div>
            </div>
          </div>
          ${bodyHtml}
        </div>
      </ha-card>
    `;

    // Bind live-grid camera streams
    if (this._viewMode === "live_grid" && this._hass) {
      this.shadowRoot.querySelectorAll("ha-camera-stream[data-live-entity]").forEach((el) => {
        const entityId = el.dataset.liveEntity;
        el.hass = this._hass;
        el.stateObj = this._hass.states[entityId];
      });
    }

    const newList = this.shadowRoot.querySelector(".events-list");
    if (newList && savedScrollTop !== null) {
      newList.scrollTop = savedScrollTop;
      requestAnimationFrame(() => {
        if (newList) newList.scrollTop = savedScrollTop;
      });
    }

    // --- Event listeners ---
    const liveGridBtn = this.shadowRoot.getElementById("toggle-live-grid");
    if (liveGridBtn) {
      liveGridBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._viewMode = this._viewMode === "live_grid" ? "events" : "live_grid";
        this._render();
      });
    }

    this.shadowRoot.querySelectorAll(".camera-tab[data-camera]").forEach((tab) => {
      tab.addEventListener("click", (e) => {
        e.stopPropagation();
        this._selectedCamera = tab.dataset.camera;
        this._applyFilterChange();
      });
    });

    this.shadowRoot.querySelectorAll(".camera-tab[data-filter]").forEach((tab) => {
      tab.addEventListener("click", (e) => {
        e.stopPropagation();
        this._selectedFilter = tab.dataset.filter;
        this._selectedTypes.clear();
        this._applyFilterChange();
      });
    });

    this.shadowRoot.querySelectorAll(".chip-btn[data-type]").forEach((chip) => {
      chip.addEventListener("click", (e) => {
        e.stopPropagation();
        const t = chip.dataset.type;
        if (this._selectedTypes.has(t)) {
          this._selectedTypes.delete(t);
        } else {
          this._selectedTypes.add(t);
        }
        this._applyFilterChange();
      });
    });

    this.shadowRoot.querySelectorAll(".chip-btn[data-date-preset]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._datePreset = btn.dataset.datePreset;
        if (this._datePreset !== "custom") {
          this._customDate = "";
        }
        this._applyFilterChange();
      });
    });

    const customDateInput = this.shadowRoot.getElementById("custom-date-input");
    if (customDateInput) {
      customDateInput.addEventListener("change", (e) => {
        e.stopPropagation();
        const val = customDateInput.value;
        if (val) {
          this._customDate = val;
          this._datePreset = "custom";
        } else {
          this._customDate = "";
          this._datePreset = "all";
        }
        this._applyFilterChange();
      });
    }

    this.shadowRoot.querySelectorAll(".event-row").forEach((row) => {
      row.addEventListener("click", (e) => {
        e.stopPropagation();
        const eventId = row.dataset.eventId;
        if (this._expandedEventId === eventId) {
          this._expandedEventId = null;
          this._lastProcessedDeepLink = null;
          this._updateUrlParam(null);
          this._render();
        } else {
          this._expandedEventId = eventId;
          this._lastProcessedDeepLink = eventId;
          this._updateUrlParam(eventId);
          this._render();
        }
      });
    });

    const loadMoreBtn = this.shadowRoot.querySelector(".load-more");
    if (loadMoreBtn) {
      loadMoreBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._offset += this._limit;
        this._fetchMoreEvents();
      });
    }

    const fullBtn = this.shadowRoot.getElementById("toggle-full");
    if (fullBtn) {
      fullBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._toggleAlarm("switch.reolink_ha_sekurity_full_alarm");
      });
    }

    const nightBtn = this.shadowRoot.getElementById("toggle-night");
    if (nightBtn) {
      nightBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._toggleAlarm("switch.reolink_ha_sekurity_night_alarm");
      });
    }

    // Load detail once for whichever event is currently expanded
    if (this._viewMode === "events" && this._expandedEventId) {
      this._loadEventDetail(this._expandedEventId);
    }
  }

  async _loadEventDetail(eventId) {
    if (this._loadingDetailFor === eventId) return;
    this._loadingDetailFor = eventId;
    let detail = null;
    try {
      detail = await this._fetchEventDetail(eventId);
    } finally {
      if (this._loadingDetailFor === eventId) {
        this._loadingDetailFor = null;
      }
    }
    if (!detail || this._expandedEventId !== eventId) return;

    this._detailCache[eventId] = detail;
    const container = this.shadowRoot.getElementById(`detail-${eventId}`);
    if (!container) return;

    const { metadata, stream_url, segments, is_active, media_missing, camera_entity } = detail;

    let html = "";
    const hasLive = is_active && camera_entity;
    const hasSegments = (segments && segments.length > 0) || !!stream_url;

    if (media_missing) {
      html += `
        <div class="media-missing-box">
          Recording files were removed from NAS (manual retention).
        </div>
      `;
    } else if (hasLive || hasSegments) {
      html += `<div class="media-grid">`;

      if (hasLive) {
        html += `
          <div class="media-panel">
            <div class="media-panel-label live-label">🔴 Live — ${(metadata.camera || "").replace(/_/g, " ")}</div>
            <ha-camera-stream id="live-${eventId}" allow-exoplayer="true" muted="true" class="live-feed"></ha-camera-stream>
          </div>
        `;
      }

      if (hasSegments) {
        const totalDuration = (segments && segments.length > 0)
          ? segments.reduce((sum, s) => sum + (s.duration || 30), 0)
          : 30;
        const videoSrc = stream_url || (segments && segments[0] ? segments[0].url : "");

        let ticksHtml = "";
        if (segments && segments.length > 1 && !stream_url) {
          let accum = 0;
          for (let i = 1; i < segments.length; i++) {
            accum += segments[i - 1].duration || 30;
            const pct = (accum / totalDuration) * 100;
            ticksHtml += `<div class="timeline-tick" style="left:${pct}%"></div>`;
          }
        }

        html += `
          <div class="media-panel">
            <div class="media-panel-label">▶ Recording${is_active ? ' <span class="recording-pulse"></span>' : ""}</div>
            <div class="video-player-container" id="vpc-${eventId}">
              <video class="active-player" id="player-${eventId}" controls autoplay playsinline src="${videoSrc}"></video>
              ${stream_url ? "" : `<video class="hidden-preload" id="preload-${eventId}" preload="auto" playsinline></video>`}
            </div>
            <div class="timeline-bar" id="timeline-${eventId}">
              ${ticksHtml}
              <div class="timeline-progress" id="progress-${eventId}" style="width:0%"></div>
              <div class="timeline-handle" id="handle-${eventId}" style="left:0%"></div>
            </div>
            <div class="timeline-info">
              <span id="time-current-${eventId}">0:00</span>
              <span class="segment-indicator" id="seg-info-${eventId}">${stream_url ? "Continuous Stream" : `Segment 1/${segments ? segments.length : 1}`}</span>
              <span id="time-total-${eventId}">${Math.floor(totalDuration / 60)}:${String(Math.floor(totalDuration % 60)).padStart(2, "0")}</span>
            </div>
          </div>
        `;
      } else if (hasLive) {
        html += `
          <div class="media-panel">
            <div class="media-panel-label">▶ Recording</div>
            <div class="empty-state">Recording in progress…</div>
          </div>
        `;
      }

      html += `</div>`;
    } else if (!is_active) {
      html += `<div class="empty-state">No segments available</div>`;
    }

    const downloadUrl = stream_url || (segments && segments[0] ? segments[0].url : "");
    const speeds = [0.5, 1, 2, 4, 8];
    const speedBtns = hasSegments && !media_missing
      ? `<div class="speed-group">${speeds
          .map(
            (s) => `<button class="speed-btn ${this._playbackRate === s ? "active" : ""}" data-speed="${s}">${s}×</button>`
          )
          .join("")}</div>`
      : `<div></div>`;

    const isPinned = !!metadata.pinned;
    html += `
      <div class="player-controls-row">
        ${speedBtns}
        <div class="action-group">
          <button class="action-btn ${isPinned ? "pinned" : ""}" id="pin-${eventId}">
            ${isPinned ? "📌 Unpin" : "📌 Pin"}
          </button>
          ${downloadUrl && !media_missing ? `<a class="action-btn" href="${downloadUrl}" download="${eventId}.mp4">⬇ Download</a>` : ""}
          <button class="action-btn danger" id="delete-${eventId}">
            ${media_missing ? "🗑 Remove from index" : "🗑 Delete"}
          </button>
        </div>
      </div>
      <div class="detail-meta">
        Started: ${metadata.started_at ? new Date(metadata.started_at).toLocaleString() : "—"}
        ${metadata.ended_at ? " | Ended: " + new Date(metadata.ended_at).toLocaleString() : ""}
        | Segments: ${(metadata.segments || []).length || metadata.segment_count || 0}
        | Type: ${metadata.event_type}
      </div>
    `;

    container.innerHTML = html;

    // Action button handlers
    const pinBtn = container.querySelector(`#pin-${eventId}`);
    if (pinBtn) {
      pinBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._togglePinEvent(eventId);
      });
    }

    const delBtn = container.querySelector(`#delete-${eventId}`);
    if (delBtn) {
      delBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (delBtn.dataset.armed === "1" || media_missing) {
          this._deleteEvent(eventId);
        } else {
          delBtn.dataset.armed = "1";
          delBtn.textContent = "Confirm delete?";
        }
      });
    }

    // Bind ha-camera-stream properties
    const streamEl = container.querySelector(`#live-${eventId}`);
    if (streamEl && camera_entity) {
      streamEl.hass = this._hass;
      streamEl.stateObj = this._hass.states[camera_entity];
    }

    const player = container.querySelector(`#player-${eventId}`);
    const preloadEl = container.querySelector(`#preload-${eventId}`);
    const progressBar = container.querySelector(`#progress-${eventId}`);
    const handlePin = container.querySelector(`#handle-${eventId}`);
    const timeCurrentEl = container.querySelector(`#time-current-${eventId}`);
    const segInfoEl = container.querySelector(`#seg-info-${eventId}`);
    const timelineBar = container.querySelector(`#timeline-${eventId}`);
    const videoContainer = container.querySelector(`#vpc-${eventId}`);

    if (videoContainer) {
      ["touchstart", "touchmove", "pointerdown", "pointermove", "click"].forEach((evtName) => {
        videoContainer.addEventListener(evtName, (e) => e.stopPropagation());
      });
    }

    // Playback speed buttons
    container.querySelectorAll(".speed-btn[data-speed]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const rate = parseFloat(btn.dataset.speed) || 1;
        this._playbackRate = rate;
        if (player) player.playbackRate = rate;
        if (preloadEl) preloadEl.playbackRate = rate;
        container.querySelectorAll(".speed-btn").forEach((b) => {
          b.classList.toggle("active", parseFloat(b.dataset.speed) === rate);
        });
      });
    });

    if (player && (stream_url || (segments && segments.length > 0))) {
      player.playbackRate = this._playbackRate;
      if (preloadEl) preloadEl.playbackRate = this._playbackRate;

      let currentSeg = 0;
      const totalDuration = (segments && segments.length > 0)
        ? segments.reduce((sum, s) => sum + (s.duration || 30), 0)
        : 30;

      const segStartTimes = [0];
      if (segments && segments.length > 0) {
        for (let i = 1; i < segments.length; i++) {
          segStartTimes.push(segStartTimes[i - 1] + (segments[i - 1].duration || 30));
        }
      }

      const preloadNext = () => {
        if (!stream_url && preloadEl && segments && currentSeg + 1 < segments.length) {
          preloadEl.src = segments[currentSeg + 1].url;
          preloadEl.load();
        }
      };

      const fmtTime = (sec) => {
        const m = Math.floor(sec / 60);
        const s = Math.floor(sec % 60);
        return `${m}:${String(s).padStart(2, "0")}`;
      };

      const updateProgress = () => {
        if (!player || (player.paused && player.ended)) return;
        const globalTime = stream_url
          ? (player.currentTime || 0)
          : (segStartTimes[currentSeg] || 0) + (player.currentTime || 0);
        const maxTime = stream_url ? (player.duration || totalDuration) : totalDuration;
        const pct = Math.min((globalTime / maxTime) * 100, 100);
        if (progressBar) progressBar.style.width = `${pct}%`;
        if (handlePin) handlePin.style.left = `${pct}%`;
        if (timeCurrentEl) timeCurrentEl.textContent = fmtTime(globalTime);
        if (segInfoEl) {
          segInfoEl.textContent = stream_url
            ? "Continuous Stream"
            : `Segment ${currentSeg + 1}/${segments ? segments.length : 1}`;
        }
      };

      player.addEventListener("timeupdate", updateProgress);
      player.addEventListener("loadeddata", () => {
        player.playbackRate = this._playbackRate;
        preloadNext();
        updateProgress();
      });

      preloadNext();

      player.addEventListener("error", () => {
        console.warn(`[SEKURITY] Video playback error for ${eventId}:`, player.error);
        if (stream_url && player.src.includes("event.mp4") && segments && segments.length > 0) {
          player.src = segments[0].url;
          player.play().catch(() => {});
        } else if (segments && currentSeg + 1 < segments.length) {
          currentSeg++;
          player.src = segments[currentSeg].url;
          player.play().catch(() => {});
        }
      });

      player.addEventListener("ended", () => {
        if (stream_url) return;
        currentSeg++;
        if (segments && currentSeg < segments.length) {
          player.src = segments[currentSeg].url;
          player.playbackRate = this._playbackRate;
          player.play().catch(() => {});
          preloadNext();
        } else if (is_active) {
          setTimeout(() => this._loadEventDetail(eventId), 5000);
        }
      });

      if (timelineBar) {
        let isDragging = false;

        const seekToClientX = (clientX) => {
          const rect = timelineBar.getBoundingClientRect();
          if (!rect.width) return;
          const clickPct = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
          const maxDuration = stream_url ? (player.duration || totalDuration) : totalDuration;
          const targetTime = clickPct * maxDuration;

          if (progressBar) progressBar.style.width = `${clickPct * 100}%`;
          if (handlePin) handlePin.style.left = `${clickPct * 100}%`;
          if (timeCurrentEl) timeCurrentEl.textContent = fmtTime(targetTime);

          if (stream_url) {
            player.currentTime = targetTime;
            if (player.paused && !isDragging) player.play().catch(() => {});
            return;
          }

          let targetSeg = 0;
          if (segments && segments.length > 0) {
            for (let i = segments.length - 1; i >= 0; i--) {
              if (targetTime >= segStartTimes[i]) {
                targetSeg = i;
                break;
              }
            }
          }

          const segLocalTime = targetTime - (segStartTimes[targetSeg] || 0);

          if (targetSeg !== currentSeg && segments && segments[targetSeg]) {
            currentSeg = targetSeg;
            player.src = segments[currentSeg].url;
            player.addEventListener(
              "loadeddata",
              () => {
                player.currentTime = segLocalTime;
                player.playbackRate = this._playbackRate || 1;
                if (player.paused && !isDragging) player.play().catch(() => {});
              },
              { once: true }
            );
          } else {
            player.currentTime = segLocalTime;
          }

          preloadNext();
        };

        const handlePointerDown = (e) => {
          e.stopPropagation();
          if (e.cancelable) e.preventDefault();
          isDragging = true;
          if (timelineBar.setPointerCapture && e.pointerId !== undefined) {
            try { timelineBar.setPointerCapture(e.pointerId); } catch (_) {}
          }
          seekToClientX(e.clientX);
        };

        const handlePointerMove = (e) => {
          if (!isDragging) return;
          e.stopPropagation();
          if (e.cancelable) e.preventDefault();
          seekToClientX(e.clientX);
        };

        const handlePointerUp = (e) => {
          if (!isDragging) return;
          e.stopPropagation();
          if (e.cancelable) e.preventDefault();
          isDragging = false;
          if (timelineBar.releasePointerCapture && e.pointerId !== undefined) {
            try { timelineBar.releasePointerCapture(e.pointerId); } catch (_) {}
          }
          if (player.paused) player.play().catch(() => {});
        };

        timelineBar.addEventListener("pointerdown", handlePointerDown);
        timelineBar.addEventListener("pointermove", handlePointerMove);
        timelineBar.addEventListener("pointerup", handlePointerUp);
        timelineBar.addEventListener("pointercancel", handlePointerUp);

        timelineBar.addEventListener("touchstart", (e) => {
          e.stopPropagation();
          if (e.touches && e.touches.length > 0) {
            handlePointerDown({
              clientX: e.touches[0].clientX,
              stopPropagation: () => e.stopPropagation(),
              preventDefault: () => { if (e.cancelable) e.preventDefault(); },
            });
          }
        }, { passive: false });

        timelineBar.addEventListener("touchmove", (e) => {
          e.stopPropagation();
          if (e.cancelable) e.preventDefault();
          if (isDragging && e.touches && e.touches.length > 0) {
            seekToClientX(e.touches[0].clientX);
          }
        }, { passive: false });

        timelineBar.addEventListener("touchend", (e) => {
          e.stopPropagation();
          if (isDragging) {
            isDragging = false;
            if (player.paused) player.play().catch(() => {});
          }
        });
      }

      const smartSeek = () => {
        let seekOffset = 0;

        if (metadata.type_upgraded_at && metadata.started_at) {
          const startedMs = new Date(metadata.started_at).getTime();
          const upgradedMs = new Date(metadata.type_upgraded_at).getTime();
          seekOffset = Math.max(0, (upgradedMs - startedMs) / 1000);
          seekOffset = Math.max(0, seekOffset - 2);
        } else if (metadata.lookback && metadata.lookback > 0) {
          seekOffset = metadata.lookback;
        }

        if (seekOffset <= 0) return;

        if (stream_url) {
          player.addEventListener("loadeddata", function seekOnLoad() {
            if (player.currentTime < 1) {
              const skipTo = Math.min(seekOffset, (player.duration || totalDuration) - 1);
              if (skipTo > 0) player.currentTime = skipTo;
            }
            player.removeEventListener("loadeddata", seekOnLoad);
          });
          return;
        }

        let targetSeg = 0;
        if (segments && segments.length > 0) {
          for (let i = segments.length - 1; i >= 0; i--) {
            if (seekOffset >= segStartTimes[i]) {
              targetSeg = i;
              break;
            }
          }
        }

        const segLocalTime = seekOffset - (segStartTimes[targetSeg] || 0);

        if (targetSeg === 0) {
          player.addEventListener("loadeddata", function seekOnLoad() {
            if (player.currentTime < 1) {
              const skipTo = Math.min(segLocalTime, player.duration - 1);
              if (skipTo > 0) player.currentTime = skipTo;
            }
            player.removeEventListener("loadeddata", seekOnLoad);
          });
        } else {
          currentSeg = targetSeg;
          player.src = segments[currentSeg].url;
          player.addEventListener("loadeddata", function seekOnLoad() {
            const skipTo = Math.min(segLocalTime, player.duration - 1);
            if (skipTo > 0) player.currentTime = skipTo;
            player.play().catch(() => {});
            player.removeEventListener("loadeddata", seekOnLoad);
          });
          preloadNext();
        }
      };
      smartSeek();
    }
  }

  getCardSize() {
    return 5;
  }
}

if (!customElements.get("reolink-ha-sekurity-card")) {
  customElements.define("reolink-ha-sekurity-card", ReolinkHaSekurityCard);
}

window.customCards = window.customCards || [];
window.customCards.push({
  type: "reolink-ha-sekurity-card",
  name: "Reolink HA Sekurity",
  description: "Security camera event timeline with alarm controls",
  preview: true,
  documentationURL: "https://github.com/jakubkmiotek/reolink_ha_sekurity",
});

console.info(
  `%c REOLINK-HA-SEKURITY %c v${CARD_VERSION} `,
  "background: #ff453a; color: white; font-weight: bold; padding: 2px 6px; border-radius: 4px 0 0 4px;",
  "background: #1c1c1e; color: #e5e5e7; padding: 2px 6px; border-radius: 0 4px 4px 0;"
);
