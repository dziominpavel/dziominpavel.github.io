// Встроенный просмотр скриншотов страницы приложения: увеличенная копия
// (первый скриншот в разметке) + ряд миниатюр; переключение на месте по
// миниатюре, стрелкам и клавишам ←/→ — новая вкладка не открывается.
// Паттерн — карточка места Wild Belarus (D1: hero + миниатюры), но копия
// не режется: атрибуты width/height/srcset меняются под каждый кадр.
//
// Без JS разметка остаётся рабочей: миниатюры — ссылки на полный вариант
// в новой вкладке, стрелки скрыты CSS (видны только под .gallery-enhanced,
// который ставит этот скрипт). Клик по самой увеличенной копии — прежний
// путь «открыть полностью» — не перехватывается.
(function () {
  var sections = document.querySelectorAll('[data-gallery]');
  if (!sections.length) return;

  sections.forEach(function (section) {
    var main = section.querySelector('.gallery-main');
    var fullLink = section.querySelector('.gallery-full');
    var count = section.querySelector('.gallery-count');
    var prevBtn = section.querySelector('.gallery-prev');
    var nextBtn = section.querySelector('.gallery-next');
    var thumbs = Array.prototype.slice.call(
      section.querySelectorAll('.gallery-thumb'));
    if (!main || !fullLink || thumbs.length < 2) return;

    section.classList.add('gallery-enhanced');
    var current = 0;

    function preload(index) {
      var thumb = thumbs[index];
      if (!thumb) return;
      var img = new Image();
      img.src = thumb.href;
    }

    function setCurrent(index, preloadNeighbors) {
      var n = thumbs.length;
      current = ((index % n) + n) % n;
      var thumb = thumbs[current];

      main.src = thumb.getAttribute('data-src');
      main.srcset = thumb.getAttribute('data-srcset');
      main.width = thumb.getAttribute('data-width');
      main.height = thumb.getAttribute('data-height');
      main.alt = thumb.getAttribute('data-alt') || '';
      fullLink.href = thumb.href;
      fullLink.setAttribute('aria-label',
        'Открыть скриншот ' + (current + 1) + ' полностью в новой вкладке');

      thumbs.forEach(function (t, i) {
        var on = i === current;
        t.classList.toggle('is-active', on);
        t.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      if (count) count.textContent = (current + 1) + ' / ' + n;

      if (preloadNeighbors) {
        preload((current + 1) % n);
        if (n > 2) preload((current - 1 + n) % n);
      }
    }

    section.addEventListener('click', function (e) {
      var thumb = e.target.closest('.gallery-thumb');
      if (!thumb) return;
      e.preventDefault();
      setCurrent(Number(thumb.getAttribute('data-index')), true);
      thumb.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });

    if (prevBtn) {
      prevBtn.addEventListener('click', function () {
        setCurrent(current - 1, true);
        thumbs[current].scrollIntoView({ block: 'nearest', inline: 'nearest' });
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener('click', function () {
        setCurrent(current + 1, true);
        thumbs[current].scrollIntoView({ block: 'nearest', inline: 'nearest' });
      });
    }

    section.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        setCurrent(current + 1, true);
        thumbs[current].scrollIntoView({ block: 'nearest', inline: 'nearest' });
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        setCurrent(current - 1, true);
        thumbs[current].scrollIntoView({ block: 'nearest', inline: 'nearest' });
      }
    });

    // Начальное состояние — первый кадр как в серверной разметке; соседей
    // заранее не грузим, предзагрузка включается с первого переключения.
    setCurrent(0, false);
  });
})();
