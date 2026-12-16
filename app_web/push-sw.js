self.addEventListener('push', (event) => {
  if (!event.data) return;
  let data = {};
  try {
    data = event.data.json();
  } catch (_) {
    data = { title: 'Sincronía', body: event.data.text() };
  }
  const title = data.title || 'Sincronía';
  const targetUrl = data.url || '/app/';
  const options = {
    body: data.body || 'Revisa tu agenda, pacientes y boletas SII.',
    icon: '/app/icons/icon-192.png',
    badge: '/app/icons/icon-192.png',
    tag: data.tag || 'sincronia-inactivity-reminder',
    data: { url: targetUrl },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetPath = (event.notification.data && event.notification.data.url) || '/app/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientsArr) => {
      for (const client of clientsArr) {
        if ('focus' in client) {
          client.focus();
          if ('navigate' in client) return client.navigate(targetPath).catch(() => client);
          return client;
        }
      }
      return self.clients.openWindow(targetPath);
    })
  );
});
