const button = document.querySelector('#checkin');
const statusBox = document.querySelector('#status');

function show(kind, title, message) {
  statusBox.className = `status ${kind}`;
  statusBox.textContent = `${title}: ${message}`;
}

button.addEventListener('click', () => {
  const token = document.querySelector('#token').value.trim();
  const sessionCode = document.querySelector('#code').value.trim();
  if (!token || !sessionCode) {
    show('error', 'Missing information', 'Enter the bearer token and temporary class code.');
    return;
  }
  if (!navigator.geolocation) {
    show('error', 'VERIFICATION_FAILED', 'This browser cannot provide a location. This is not an absence.');
    return;
  }

  button.disabled = true;
  show('neutral', 'Checking', 'Requesting one-time location evidence...');
  navigator.geolocation.getCurrentPosition(async (position) => {
    try {
      const response = await fetch('/api/check-in', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`,
        },
        body: JSON.stringify({
          session_code: sessionCode,
          latitude: position.coords.latitude,
          longitude: position.coords.longitude,
          accuracy_m: position.coords.accuracy,
        }),
      });
      const result = await response.json();
      const kind = result.state === 'PRESENT' ? 'ok' : result.state === 'PENDING_REVIEW' ? 'review' : 'error';
      show(kind, result.state || 'RESULT', result.message || 'Request completed.');
    } catch (_err) {
      show('error', 'VERIFICATION_FAILED', 'The service request failed. No absence was created.');
    } finally {
      button.disabled = false;
    }
  }, (_error) => {
    button.disabled = false;
    show('error', 'VERIFICATION_FAILED', 'Location was unavailable or permission was denied. This is not an absence.');
  }, { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 });
});
