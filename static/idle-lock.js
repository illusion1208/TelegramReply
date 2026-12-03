(function () {
  var enabled = false, lastTouch = 0, pending = false;
  var originalFetch = window.fetch.bind(window);
  function lock() {
    document.documentElement.style.visibility = 'hidden';
    location.replace('/unlock?next=' + encodeURIComponent(location.pathname));
  }
  window.fetch = function () {
    return originalFetch.apply(null, arguments).then(function (response) {
      if (response.status === 401) lock();
      return response;
    });
  };
  function check() {
    return originalFetch('/auth/session').then(function (response) { return response.json(); }).then(function (data) {
      enabled = data.enabled;
      if (data.locked) lock();
      else document.documentElement.style.visibility = '';
      return !data.locked;
    }).catch(function () { if (enabled && Date.now() - lastTouch >= 3600000) lock(); return false; });
  }
  function activity(event) {
    if (!enabled || pending || (event && !event.isTrusted) || document.hidden || Date.now() - lastTouch < 30000) return;
    pending = true;
    originalFetch('/auth/activity', {method:'POST', headers:{'X-Requested-With':'TelegramReply'}}).then(function (response) {
      if (response.status === 401) lock();
      if (response.ok) lastTouch = Date.now();
    }).finally(function () { pending = false; }).catch(function () {});
  }
  check().then(function (unlocked) { if (unlocked) activity(); });
  ['pointerdown','keydown','input','scroll'].forEach(function (name) { document.addEventListener(name, activity, {passive:true,capture:true}); });
  document.addEventListener('visibilitychange', function () {
    if (enabled && document.hidden) document.documentElement.style.visibility = 'hidden';
    if (!document.hidden) check();
  });
  window.addEventListener('focus', check);
  window.addEventListener('pageshow', function (event) {
    if (event.persisted && enabled) document.documentElement.style.visibility = 'hidden';
    check();
  });
  setInterval(function () { if (enabled) check(); }, 15000);
})();
