// One-shot local preview only. Attendance decisions remain server-side.
export function boundaryDiagnostic(sample, boundary) {
  const keys = ['latitude', 'longitude', 'radius_m', 'accuracy_limit_m'];
  if (!boundary || keys.some(key => !Number.isFinite(boundary[key])) ||
      Math.abs(boundary.latitude) > 90 || Math.abs(boundary.longitude) > 180 ||
      boundary.radius_m <= 0 || boundary.accuracy_limit_m <= 0) {
    throw new Error('Enter a valid boundary centre, radius and maximum uncertainty first.');
  }
  if (!sample || ['latitude', 'longitude', 'accuracy_m'].some(key => !Number.isFinite(sample[key])) ||
      Math.abs(sample.latitude) > 90 || Math.abs(sample.longitude) > 180 || sample.accuracy_m <= 0) {
    throw new Error('The browser returned an unusable location sample.');
  }
  const radians = degrees => degrees * Math.PI / 180;
  const a = Math.sin(radians(sample.latitude - boundary.latitude) / 2) ** 2 +
    Math.cos(radians(sample.latitude)) * Math.cos(radians(boundary.latitude)) *
    Math.sin(radians(sample.longitude - boundary.longitude) / 2) ** 2;
  const distance = 2 * 6371000 * Math.asin(Math.sqrt(Math.min(1, Math.max(0, a))));
  const accuracy = sample.accuracy_m;
  let reason;
  if (accuracy > boundary.accuracy_limit_m) reason = 'UNAVAILABLE: reported uncertainty exceeds the configured limit.';
  else if (distance + accuracy <= boundary.radius_m) reason = 'INSIDE: the uncertainty area fits inside this boundary.';
  else if (distance - accuracy > boundary.radius_m) reason = 'OUTSIDE: the uncertainty area is outside this boundary.';
  else reason = 'UNCERTAIN: the uncertainty area overlaps the boundary edge.';
  return `${reason} Distance from centre: ${distance.toFixed(1)} m. Reported uncertainty: ${accuracy.toFixed(1)} m. ` +
    `Radius: ${boundary.radius_m} m. Maximum uncertainty: ${boundary.accuracy_limit_m} m. ` +
    `Distance + uncertainty: ${(distance + accuracy).toFixed(1)} m (must be at most the radius). ` +
    'Local preview using the form values at the time of the click; no attendance was submitted. This sample is not stored or sent to the app server.';
}

export function locationFailure(error, options = {}) {
  if (error?.code === 1) {
    const ua = options?.userAgent || '';
    const isIOS = /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && Boolean(options?.hasTouch));
    if (isIOS && Number.isFinite(options?.elapsedMs) && options.elapsedMs < 200) {
      const appName = /CriOS\//i.test(ua) ? 'Chrome' : 'Safari Websites';
      return `Location permission was denied immediately by iOS (no prompt shown). Enable Location Services for ${appName} in iOS Settings (Privacy & Security → Location Services), then retry.`;
    }
    return 'Location permission was denied. Check browser app and website location permissions.';
  }
  if (error?.code === 2) return 'The device could not obtain a location. Check location services and retry where reception is better.';
  if (error?.code === 3) return 'The location request timed out after 12 seconds. Retry where reception is better.';
  return 'The browser could not provide a location. Check location permissions and services.';
}

export function checkpointLocationFeedback(message, state, accuracy) {
  // Only interpret the server's location-specific response, never a timeout or auth failure.
  if (!message?.startsWith('Location was not confirmed.')) return message;
  const reasons = {
    PENDING_REVIEW: 'UNCERTAIN: the location sample submitted with this scan overlaps the saved boundary edge.',
    OUTSIDE_GEOFENCE: 'OUTSIDE: the location sample submitted with this scan is outside the saved boundary.',
    VERIFICATION_FAILED: 'UNAVAILABLE: the submitted location sample is unusable or exceeds the saved uncertainty limit.',
  };
  if (!reasons[state]) return message;
  const detail = Number.isFinite(accuracy) && accuracy > 0 ? ` Reported uncertainty for this scan: ${accuracy.toFixed(1)} m.` : '';
  return reasons[state] + detail + ' This is a fresh sample, separate from the admin preview. No absence was created; rescan or request review.';
}
