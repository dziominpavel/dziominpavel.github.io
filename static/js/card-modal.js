// Увеличенная карточка (модалка) главной: клик по растянутой шапке карточки
// (.card-head::after накрывает всю карточку) открывает единственный нативный
// <dialog>, внутрь клонируется карточка сетки с модификатором .card-expanded
// (полное описание без обрезки рисуется CSS).
//
// Кнопки внутри карточки обработчик не трогает: они не внутри .card-head
// и лежат выше растянутого псевдоэлемента (z-index в style.css).
// Без JS (или без поддержки <dialog>) клик остаётся обычной навигацией
// по ссылке шапки — fallback из шаблона карточки.
//
// Ссылка «Подробнее» добавляется в клон только скачиваемым карточкам:
// генератор ставит им data-detail="<slug>/", web-карточкам — нет.
(function () {
  var dialog = document.getElementById('card-dialog');
  if (!dialog || typeof dialog.showModal !== 'function') return;
  var content = dialog.querySelector('.card-dialog-content');
  var closeBtn = document.getElementById('card-dialog-close');
  // Скелета диалога нет — не перехватываем навигацию: клик уйдёт по ссылке шапки.
  if (!content || !closeBtn) return;
  var trigger = null;  // ссылка-источник: на неё вернётся фокус при закрытии

  function openFor(card, headLink) {
    var clone = card.cloneNode(true);
    clone.classList.add('card-expanded');
    // Inline-состояние волны фильтра (animation/animationDelay) в диалог
    // не тащим: сбрасываем style целиком, а не по перечисленным свойствам.
    clone.removeAttribute('style');

    var detail = card.getAttribute('data-detail');
    if (detail) {
      var more = document.createElement('a');
      more.className = 'btn btn-secondary';
      more.href = detail;
      more.textContent = 'Подробнее';
      var actions = clone.querySelector('.card-actions');
      if (actions) actions.insertBefore(more, actions.querySelector('.icon-btn'));
    }

    content.replaceChildren(clone);
    trigger = headLink;
    dialog.showModal();
    closeBtn.focus();
  }

  // Делегирование на сетку: два слушателя вместо пары на каждой карточке.
  // Кнопки действий не внутри .card-head — closest() даёт null, они не трогаются.
  function activate(e) {
    var head = e.target.closest('.card-head');
    if (!head) return;
    e.preventDefault();
    openFor(head.closest('.card'), head);
  }

  var grid = document.querySelector('.grid');
  if (grid) {
    grid.addEventListener('click', activate);
    // Enter на ссылке срабатывает сам (click выше); Space у ссылки только
    // скроллит страницу — перехватываем его как активацию кнопки-триггера.
    grid.addEventListener('keydown', function (e) {
      if (e.key === ' ') activate(e);
    });
  }

  closeBtn.addEventListener('click', function () { dialog.close(); });

  // Клик по затемнению: клик по самому dialog (не по контенту внутри).
  dialog.addEventListener('click', function (e) {
    if (e.target === dialog) dialog.close();
  });

  // Esc — нативный cancel у <dialog>; здесь только возврат фокуса.
  dialog.addEventListener('close', function () {
    if (trigger) {
      trigger.focus({ preventScroll: true });
      trigger = null;
    }
  });
})();
