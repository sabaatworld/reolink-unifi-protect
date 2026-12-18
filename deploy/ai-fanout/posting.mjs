// Pure posting-decision helpers for the AI box fan-out.
// Present-or-changed boxes post at the fast cadence; unchanged empty
// reports post only at the heartbeat cadence (event timeout / wedge
// detection in the bridge depends on the empty heartbeat).

export function shouldPost({
  nowMs,
  boxesJson,
  lastPostMs,
  lastSentJson,
  fastMs,
  heartbeatMs,
  posting,
  frameKey,
  lastSentFrameKey,
}) {
  if (!posting) return false;
  const elapsed = nowMs - lastPostMs;
  const hasNewFrame = frameKey === undefined || frameKey !== lastSentFrameKey;
  if ((boxesJson !== '[]' && hasNewFrame) || boxesJson !== lastSentJson) {
    return elapsed >= fastMs;
  }
  return elapsed >= heartbeatMs;
}

export function buildPostBody(boxes, frame) {
  if (!boxes.length || !frame) return { boxes };
  return { boxes, frameWallMs: frame.receivedAtMs, frameMicroseconds: frame.microseconds };
}
