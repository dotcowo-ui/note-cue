'use strict';

const crypto = require('node:crypto');

const NOISE_ONLY_RE = /^(收到|好的|好|ok|okay|嗯|嗯嗯|谢谢|感谢|哈哈+|呵呵+|赞|牛|666+|1|\+1|加油|辛苦了?|明白|了解|知道了?|[。，,.!?！？~～\s]+)$/i;
const DATE_HINT_RE = /(截止|截稿|截至|之前|前交|提交|报名|作业|考试|答辩|汇报|会议|开会|打卡|填表|填写|收集|通知|明天|后天|大后天|本周|下周|周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}月\d{1,2}[日号]?|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[:：]\d{2}|deadline|ddl)/i;

function formatShanghaiTime(iso) {
  if (!iso) return '无明确截止日期';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(d);
  } catch {
    return d.toISOString();
  }
}

function formatRemaining(ms) {
  if (ms <= 0) return '已到截止时间';
  const totalHours = Math.floor(ms / 3_600_000);
  const days = Math.floor(totalHours / 24);
  const hours = totalHours % 24;
  if (days >= 1) {
    return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`;
  }
  const mins = Math.max(1, Math.floor(ms / 60_000));
  return totalHours >= 1 ? `${totalHours} 小时` : `${mins} 分钟`;
}

function getShanghaiNowString(now = new Date()) {
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      weekday: 'long',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(now);
  } catch {
    return now.toISOString();
  }
}

function isLikelyNoise(text) {
  const clean = String(text || '').trim();
  if (!clean) return true;
  if (DATE_HINT_RE.test(clean)) return false;
  if (clean.length < 6) return true;
  if (NOISE_ONLY_RE.test(clean)) return true;
  return false;
}

const DUPLICATE_WINDOW_MS = 7 * 86_400_000;
const DUPLICATE_SIMILARITY = 0.7;
const FINAL_REMINDER_MS = 3 * 3_600_000;
const FINAL_REMINDER_MIN_GAP_MS = 2 * 3_600_000;
// 数字、星期、时段或「取消/延期」等不同，视为通知有更新，不能当重复过滤
const KEY_FACT_RE = /\d+|(?:周|星期)[一二三四五六日天]|今天|明天|后天|上午|中午|下午|晚上|取消|延期|推迟|延长|提前|改为|改到|更正|更新/g;

function keyFacts(text) {
  return [...new Set(String(text || '').match(KEY_FACT_RE) || [])].sort().join('|');
}

function textSimilarity(a, b) {
  const bigrams = (text) => {
    const clean = String(text || '').replace(/[^\p{L}\p{N}]/gu, '').toLowerCase();
    const set = new Set();
    for (let i = 0; i < clean.length - 1; i += 1) set.add(clean.slice(i, i + 2));
    return set;
  };
  const x = bigrams(a);
  const y = bigrams(b);
  if (!x.size || !y.size) return 0;
  let common = 0;
  for (const g of x) if (y.has(g)) common += 1;
  return (2 * common) / (x.size + y.size);
}

function isSameNotice(item, { text, deadlineAt, nowMs }) {
  if (item.groupId === 'manual' || !['active', 'acked'].includes(item.status)) return false;
  if ((item.deadlineAt || null) !== (deadlineAt || null)) return false;
  if (nowMs - new Date(item.createdAt).getTime() > DUPLICATE_WINDOW_MS) return false;
  const stored = String(text).slice(0, 400);
  return (
    keyFacts(item.rawText) === keyFacts(stored) &&
    textSimilarity(item.rawText, stored) >= DUPLICATE_SIMILARITY
  );
}

function parseJsonObjectFromReply(raw) {
  const str = String(raw || '').trim();
  if (!str) return null;
  const fenced = str.match(/```(?:json)?\s*([\s\S]*?)```/i);
  const candidate = fenced ? fenced[1].trim() : str;
  const start = candidate.indexOf('{');
  const end = candidate.lastIndexOf('}');
  if (start === -1 || end === -1 || end <= start) return null;
  try {
    return JSON.parse(candidate.slice(start, end + 1));
  } catch {
    return null;
  }
}

function normalizeDeadlineIso(val) {
  if (!val || typeof val !== 'string') return null;
  const trimmed = val.trim();
  if (!trimmed || /^null$/i.test(trimmed)) return null;
  const hasTz = /[zZ]|[+-]\d{2}:?\d{2}$/.test(trimmed);
  let normalized = trimmed.replace(' ', 'T');
  if (/^\d{4}-\d{2}-\d{2}$/.test(normalized)) {
    normalized = `${normalized}T23:59:00+08:00`;
  } else if (!hasTz && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(normalized)) {
    normalized = normalized.length === 16 ? `${normalized}:00+08:00` : `${normalized}+08:00`;
  }
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

async function extractGroupNotice({ text, groupId, groupName, senderName, llmClient, now = new Date() }) {
  if (isLikelyNoise(text)) {
    return { relevant: false, reason: 'noise' };
  }

  const systemPrompt = [
    '你是一个专门负责从 QQ 群消息中提取「重要通知、任务、作业、报名、会议、活动或带截止日期事项」的助手。',
    `当前北京时间：${getShanghaiNowString(now)}（时区 +08:00）。`,
    '请判断用户发来的这条群消息是否属于需要收集并提醒主人的重要事项/通知/待办。闲聊、表情、附和、无实质内容的消息返回 relevant=false。',
    '请严格只输出一个 JSON 对象，不要输出任何额外解释或 markdown，格式如下：',
    '{"relevant": true/false, "title": "简短标题(<=28字)", "summary": "核心要点(<=120字)", "deadline": "YYYY-MM-DDTHH:mm:ss+08:00 或 null", "deadlineText": "原文中的时间表述或空字符串"}',
    '规则：',
    '1. 如果提到了明确或相对日期（如明天、本周五、12月25日前），请结合当前北京时间换算成准确的 +08:00 ISO 时间；若只说了日期没说具体几点，默认 23:59:00+08:00。',
    '2. 如果完全没有截止日期，deadline 填 null，但若是重要群公告/需要关注的任务，relevant 仍可为 true。',
  ].join('\n');

  const prompt = [
    `群：${groupName || groupId}`,
    `发送人：${senderName || '群成员'}`,
    `消息内容：${text}`,
  ].join('\n');

  const res = await llmClient.chat({
    prompt,
    groupId: null,
    userId: 'collector',
    systemPromptOverride: systemPrompt,
  });

  if (!res.ok) {
    return { relevant: false, reason: 'llm_error', error: res.reply };
  }

  const parsed = parseJsonObjectFromReply(res.reply);
  if (!parsed || typeof parsed.relevant !== 'boolean') {
    return { relevant: false, reason: 'parse_failed' };
  }
  if (!parsed.relevant) {
    return { relevant: false, reason: 'not_relevant' };
  }

  return {
    relevant: true,
    title: String(parsed.title || text.slice(0, 28)).trim().slice(0, 40),
    summary: String(parsed.summary || text.slice(0, 120)).trim().slice(0, 200),
    deadlineAt: normalizeDeadlineIso(parsed.deadline),
    deadlineText: String(parsed.deadlineText || '').trim().slice(0, 60),
  };
}

class DeadlineTracker {
  constructor({ store, llmClient, pushPrivate }) {
    this.store = store;
    this.llmClient = llmClient;
    this.pushPrivate = pushPrivate;
    this.timer = null;
    this.groupNameCache = new Map();
  }

  start(intervalMs = 60_000) {
    if (this.timer) return;
    this.timer = setInterval(() => {
      this.tick().catch(() => {});
    }, intervalMs);
    if (this.timer.unref) this.timer.unref();
  }

  stop() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  setGroupName(groupId, name) {
    if (groupId && name) {
      this.groupNameCache.set(String(groupId), String(name));
    }
  }

  _isWatchedGroup(groupId) {
    const cfg = this.store.state.config;
    if (!groupId) return false;
    const gid = String(groupId);
    if (Array.isArray(cfg.disabledGroups) && cfg.disabledGroups.map(String).includes(gid)) {
      return false;
    }
    if (Array.isArray(cfg.watchGroups) && cfg.watchGroups.length > 0) {
      return cfg.watchGroups.map(String).includes(gid);
    }
    return true;
  }

  _hashMessage(groupId, text) {
    return crypto.createHash('sha1').update(`${groupId}:${String(text).trim()}`).digest('hex').slice(0, 12);
  }

  async processGroupMessage({ groupId, groupName = '', senderId = '', senderName = '', text, now = new Date() }) {
    const cfg = this.store.state.config;
    if (!cfg.collectorEnabled) {
      return { collected: false, reason: 'collector_disabled' };
    }
    if (!this._isWatchedGroup(groupId)) {
      return { collected: false, reason: 'group_not_watched' };
    }

    const cleanText = String(text || '').trim();
    if (isLikelyNoise(cleanText)) {
      return { collected: false, reason: 'noise' };
    }

    const msgHash = this._hashMessage(groupId, cleanText);
    const dup = this.store.state.trackedItems.find(
      (it) => it.msgHash === msgHash && it.status === 'active',
    );
    if (dup) {
      return { collected: false, reason: 'duplicate', item: dup };
    }

    const resolvedGroupName = groupName || this.groupNameCache.get(String(groupId)) || '';
    const extracted = await extractGroupNotice({
      text: cleanText,
      groupId,
      groupName: resolvedGroupName,
      senderName,
      llmClient: this.llmClient,
      now,
    });

    if (!extracted.relevant) {
      return { collected: false, reason: extracted.reason || 'not_relevant' };
    }

    const sameTitleDup = this.store.state.trackedItems.find(
      (it) =>
        it.status === 'active' &&
        String(it.groupId) === String(groupId) &&
        it.title === extracted.title &&
        it.deadlineAt === extracted.deadlineAt,
    );
    if (sameTitleDup) {
      return { collected: false, reason: 'duplicate_title', item: sameTitleDup };
    }

    // 同一通知被转发到其他群、或换个说法重发：只保留第一条
    const similarDup = this.store.state.trackedItems.find((it) =>
      isSameNotice(it, { text: cleanText, deadlineAt: extracted.deadlineAt, nowMs: now.getTime() }),
    );
    if (similarDup) {
      this.store.addLog({
        source: 'collector',
        module: '重复通知过滤',
        eventType: 'collector.duplicate',
        groupId: String(groupId),
        userId: String(senderId || ''),
        input: extracted.title,
        reply: `与 ${similarDup.id} 重复，未推送`,
        status: 'ok',
        elapsedMs: 0,
      });
      return { collected: false, reason: 'duplicate_similar', item: similarDup };
    }

    const nowIso = now.toISOString();
    const item = {
      id: `tk-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      msgHash,
      groupId: String(groupId),
      groupName: resolvedGroupName,
      senderId: String(senderId || ''),
      senderName: String(senderName || ''),
      rawText: cleanText.slice(0, 400),
      title: extracted.title,
      summary: extracted.summary,
      deadlineAt: extracted.deadlineAt,
      deadlineText: extracted.deadlineText,
      status: 'active',
      initialNotifiedAt: null,
      lastRemindedAt: null,
      reminderCount: 0,
      ackedAt: null,
      ackMessage: null,
      createdAt: nowIso,
    };

    this.store.state.trackedItems.unshift(item);
    if (this.store.state.trackedItems.length > 200) {
      this.store.state.trackedItems.length = 200;
    }
    this.store.bumpStat('collectedItems');

    let delivered = false;
    if (cfg.notifyOnExtract !== false && cfg.targetUserId && typeof this.pushPrivate === 'function') {
      const deadlineLine = item.deadlineAt
        ? `${formatShanghaiTime(item.deadlineAt)}${item.deadlineText ? `（${item.deadlineText}）` : ''}`
        : '无明确截止日期';
      const msg = [
        '【群消息收集】',
        `来源群：${item.groupName || item.groupId}${item.senderName ? `（${item.senderName}）` : ''}`,
        `事项：${item.title}`,
        `要点：${item.summary}`,
        `截止：${deadlineLine}`,
        `编号：${item.id}`,
        item.deadlineAt
          ? `（将在截止前 ${cfg.remindBeforeDays || 3} 天起每日催办，私聊回复任意内容即可停止）`
          : '（无明确截止日期，仅作通知不重复催办）',
      ].join('\n');

      const res = await this.pushPrivate(cfg.targetUserId, msg);
      delivered = Boolean(res?.delivered);
      item.initialNotifiedAt = nowIso;
      this.store.save();

      this.store.addLog({
        source: delivered ? `onebot-${res.channel}` : 'collector',
        module: '群消息收集',
        eventType: 'collector.notify',
        groupId: item.groupId,
        userId: String(cfg.targetUserId),
        input: item.title,
        reply: msg,
        status: delivered ? 'ok' : 'warn',
        elapsedMs: 0,
      });
    } else {
      this.store.addLog({
        source: 'collector',
        module: '群消息收集',
        eventType: 'collector.saved',
        groupId: item.groupId,
        userId: String(senderId || ''),
        input: item.title,
        reply: cfg.targetUserId ? '已入库（未开启即时推送）' : '已入库（尚未配置目标接收 QQ 号）',
        status: 'ok',
        elapsedMs: 0,
      });
    }

    return { collected: true, item, delivered };
  }

  addManual({ title, summary = '', deadlineAt, deadlineText = '', remindBeforeDays = null, groupName = '手动添加' }) {
    const nowIso = new Date().toISOString();
    const normalizedDeadline = normalizeDeadlineIso(deadlineAt);
    const item = {
      id: `tk-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      msgHash: this._hashMessage('manual', `${title}:${normalizedDeadline || ''}`),
      groupId: 'manual',
      groupName: String(groupName || '手动添加'),
      senderId: String(this.store.state.config.targetUserId || 'owner'),
      senderName: String(this.store.state.config.targetUserName || '主人'),
      rawText: String(summary || title).slice(0, 400),
      title: String(title || '').trim().slice(0, 40),
      summary: String(summary || title).trim().slice(0, 200),
      deadlineAt: normalizedDeadline,
      deadlineText: String(deadlineText || '').trim().slice(0, 60),
      remindBeforeDays: remindBeforeDays !== null && remindBeforeDays !== undefined
        ? Math.max(1, Math.min(60, Number(remindBeforeDays) || 3))
        : null,
      status: 'active',
      initialNotifiedAt: nowIso,
      lastRemindedAt: null,
      reminderCount: 0,
      ackedAt: null,
      ackMessage: null,
      createdAt: nowIso,
    };
    this.store.state.trackedItems.unshift(item);
    if (this.store.state.trackedItems.length > 200) {
      this.store.state.trackedItems.length = 200;
    }
    this.store.bumpStat('collectedItems');
    this.store.save();
    return item;
  }

  async tick(nowMs = Date.now()) {
    const cfg = this.store.state.config;
    if (!cfg.collectorEnabled) return [];

    const defaultRemindBeforeDays = Math.max(1, Number(cfg.remindBeforeDays) || 3);
    const intervalMs = Math.max(1, Number(cfg.remindIntervalHours) || 24) * 3_600_000;
    const initialGraceMs = Math.min(intervalMs, 12 * 3_600_000);
    const triggered = [];
    let dirty = false;

    for (const item of this.store.state.trackedItems) {
      if (item.status !== 'active' || !item.deadlineAt) continue;
      const deadlineMs = new Date(item.deadlineAt).getTime();
      if (Number.isNaN(deadlineMs)) continue;

      if (nowMs > deadlineMs + 86_400_000) {
        item.status = 'expired';
        dirty = true;
        continue;
      }

      const itemRemindBeforeMs =
        Math.max(1, Number(item.remindBeforeDays ?? defaultRemindBeforeDays) || defaultRemindBeforeDays) * 86_400_000;
      const remainingMs = deadlineMs - nowMs;
      if (remainingMs <= 0 || remainingMs > itemRemindBeforeMs) continue;

      if (item.lastRemindedAt) {
        const sinceLast = nowMs - new Date(item.lastRemindedAt).getTime();
        if (sinceLast < intervalMs) continue;
      } else if (item.initialNotifiedAt) {
        const sinceInitial = nowMs - new Date(item.initialNotifiedAt).getTime();
        // 首次通知后 12 小时内不催办；当天截止的事项只在最后 3 小时补一次提醒
        const finalReminderDue =
          remainingMs <= FINAL_REMINDER_MS && sinceInitial >= FINAL_REMINDER_MIN_GAP_MS;
        if (sinceInitial < initialGraceMs && !finalReminderDue) continue;
      }

      if (!cfg.targetUserId || typeof this.pushPrivate !== 'function') continue;

      const msg = [
        `【截止临近催办】还剩 ${formatRemaining(remainingMs)}`,
        `事项：${item.title}`,
        `截止：${formatShanghaiTime(item.deadlineAt)}${item.deadlineText ? `（${item.deadlineText}）` : ''}`,
        `来源群：${item.groupName || item.groupId}`,
        `要点：${item.summary}`,
        `编号：${item.id}`,
        '（直接回复我任意内容，即可停止催办）',
      ].join('\n');

      const res = await this.pushPrivate(cfg.targetUserId, msg);
      item.lastRemindedAt = new Date(nowMs).toISOString();
      item.reminderCount = (item.reminderCount || 0) + 1;
      dirty = true;
      triggered.push(item);

      this.store.bumpStat('deadlineRemindersSent');
      this.store.addLog({
        source: res?.delivered ? `onebot-${res.channel}` : 'collector',
        module: '截止催办',
        eventType: 'collector.remind',
        groupId: item.groupId,
        userId: String(cfg.targetUserId),
        input: `${item.title}（第 ${item.reminderCount} 次）`,
        reply: msg,
        status: res?.delivered ? 'ok' : 'warn',
        elapsedMs: 0,
      });
    }

    if (dirty) this.store.save();
    return triggered;
  }

  handleTargetReply({ userId, text, now = new Date() }) {
    const cfg = this.store.state.config;
    if (!cfg.targetUserId || String(userId) !== String(cfg.targetUserId)) {
      return { acked: false, items: [] };
    }

    const cleanText = String(text || '').trim();
    const nowMs = now.getTime();
    const remindBeforeMs = Math.max(1, Number(cfg.remindBeforeDays) || 3) * 86_400_000;

    // 1. 如果明确包含编号 tk-xxx，仅确认对应事项
    const idMatch = cleanText.match(/tk-[a-z0-9-]+/i);
    if (idMatch) {
      const target = this.store.state.trackedItems.find(
        (it) => it.id.toLowerCase() === idMatch[0].toLowerCase() && it.status === 'active',
      );
      if (target) {
        this._markAcked(target, cleanText, now);
        return {
          acked: true,
          items: [target],
          reply: `已收到回应，已停止催办：[${target.id}] ${target.title}`,
        };
      }
    }

    // 2. 否则，优先停止所有「已经进入催办/已催办过」的活跃事项
    const active = this.store.state.trackedItems.filter((it) => it.status === 'active');
    const defaultRemindBeforeDays = Math.max(1, Number(cfg.remindBeforeDays) || 3);
    const nagging = active.filter((it) => {
      if (it.lastRemindedAt) return true;
      if (!it.deadlineAt) return false;
      const diff = new Date(it.deadlineAt).getTime() - nowMs;
      const itemMs = Math.max(1, Number(it.remindBeforeDays ?? defaultRemindBeforeDays) || defaultRemindBeforeDays) * 86_400_000;
      return diff <= itemMs;
    });

    let toAck = nagging;
    // 如果还没有进入 3 天窗口的事项，但刚收到过首次通知，则停止最近一条带截止日期的活跃事项
    if (toAck.length === 0) {
      const recentWithDeadline = active.find((it) => Boolean(it.deadlineAt));
      if (recentWithDeadline) {
        toAck = [recentWithDeadline];
      }
    }

    if (toAck.length === 0) {
      return { acked: false, items: [] };
    }

    for (const it of toAck) {
      this._markAcked(it, cleanText, now);
    }

    const titles = toAck.map((it) => `「${it.title}」`).join('、');
    return {
      acked: true,
      items: toAck,
      reply: `已收到你的回应，已停止催办：${titles}（共 ${toAck.length} 项）。发送 /tasks 可查看剩余待办。`,
    };
  }

  _markAcked(item, ackMessage, now = new Date()) {
    item.status = 'acked';
    item.ackedAt = now.toISOString();
    item.ackMessage = String(ackMessage || '').slice(0, 120);
    this.store.bumpStat('deadlineAcked');
    this.store.save();
  }

  ackById(id, ackMessage = '控制台手动停止') {
    const item = this.store.state.trackedItems.find((it) => it.id === id);
    if (!item) return null;
    if (item.status !== 'acked') {
      this._markAcked(item, ackMessage);
    }
    return item;
  }

  removeById(id) {
    const idx = this.store.state.trackedItems.findIndex((it) => it.id === id);
    if (idx === -1) return false;
    this.store.state.trackedItems.splice(idx, 1);
    this.store.save();
    return true;
  }

  listActive() {
    return this.store.state.trackedItems.filter((it) => it.status === 'active');
  }
}

module.exports = {
  DeadlineTracker,
  extractGroupNotice,
  isLikelyNoise,
  normalizeDeadlineIso,
  formatShanghaiTime,
};
