(function () {
  var params = new URLSearchParams(window.location.search);
  var urlLang = params.get('lang');
  var lang = 'en';

  if (urlLang === 'fr' || urlLang === 'en') {
    lang = urlLang;
    try { localStorage.setItem('site-lang', lang); } catch (e) {}
  } else {
    var stored = null;
    try { stored = localStorage.getItem('site-lang'); } catch (e) {}
    if (stored === 'fr' || stored === 'en') {
      lang = stored; // choix fait avec le bouton de langue
    } else {
      // Langue principale du navigateur : FR pour fr et fr-xx, EN sinon
      var nav = (navigator.languages && navigator.languages[0]) || navigator.language || '';
      if (/^fr(-|$)/i.test(nav)) lang = 'fr';
    }
  }

  document.documentElement.lang = lang;
  document.documentElement.classList.add('lang-' + lang);
})();
