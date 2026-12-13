// Shared by Hugo and the standalone Sesame workshop. Exclude previews and the Pages mirror.
(() => {
  if (location.origin !== 'https://sunflw.com') return;

  // The Google tag for GA4 stream G-R4X2LSCB08 already tracks history changes.
  window.dataLayer = window.dataLayer || [];
  window.gtag = function () { window.dataLayer.push(arguments); };
  window.gtag('js', new Date());
  const tag = document.createElement('script');
  tag.async = true;
  tag.src = 'https://www.googletagmanager.com/gtm.js?id=GTM-WW6KPW97';
  document.head.appendChild(tag);
})();
