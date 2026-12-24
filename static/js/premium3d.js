/*
 * Community Polls premium interactions — no dependencies.
 *   * Scroll reveal via IntersectionObserver (re-initialised after HTMX swaps)
 *   * Subtle 3D hover tilt + light shine on [data-tilt] cards
 *   * Glowing click ripple on .btn-glow buttons
 *   * Selected voting-option highlight (see _vote_form.html: .vote-option)
 *
 * Everything respects prefers-reduced-motion and degrades silently on touch
 * devices or browsers without the needed APIs.
 */
(function () {
  'use strict';

  var reduceMotion = window.matchMedia &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var finePointer = window.matchMedia &&
    window.matchMedia('(hover: hover) and (pointer: fine)').matches;

  /* --- Scroll reveal ----------------------------------------------------- */
  var observer = ('IntersectionObserver' in window) && !reduceMotion
    ? new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.classList.add('is-visible');
            observer.unobserve(entry.target);
          }
        });
      }, { threshold: 0.12, rootMargin: '0px 0px -6% 0px' })
    : null;

  function initReveal(root) {
    (root || document).querySelectorAll('.reveal:not(.is-visible)').forEach(function (el) {
      if (observer) { observer.observe(el); } else { el.classList.add('is-visible'); }
    });
  }

  /* --- 3D hover tilt ------------------------------------------------------ */
  function initTilt(root) {
    if (reduceMotion || !finePointer) return;
    (root || document).querySelectorAll('[data-tilt]:not([data-tilt-on])').forEach(function (card) {
      card.setAttribute('data-tilt-on', '1');
      var rect = null;
      card.addEventListener('mouseenter', function () {
        rect = card.getBoundingClientRect();
      });
      card.addEventListener('mousemove', function (e) {
        if (!rect) rect = card.getBoundingClientRect();
        var px = (e.clientX - rect.left) / rect.width;
        var py = (e.clientY - rect.top) / rect.height;
        var rx = ((0.5 - py) * 7).toFixed(2);
        var ry = ((px - 0.5) * 9).toFixed(2);
        card.style.transform = 'rotateX(' + rx + 'deg) rotateY(' + ry + 'deg) translateY(-3px)';
        card.style.setProperty('--mx', (px * 100).toFixed(1) + '%');
        card.style.setProperty('--my', (py * 100).toFixed(1) + '%');
      });
      card.addEventListener('mouseleave', function () {
        rect = null;
        card.style.transform = '';
      });
    });
  }

  /* --- Glow click ripple --------------------------------------------------- */
  document.addEventListener('click', function (e) {
    var btn = e.target.closest('.btn-glow');
    if (!btn || reduceMotion) return;
    var rect = btn.getBoundingClientRect();
    var d = Math.max(rect.width, rect.height) * 1.1;
    var ripple = document.createElement('span');
    ripple.className = 'ripple';
    ripple.style.width = ripple.style.height = d + 'px';
    ripple.style.left = (e.clientX - rect.left - d / 2) + 'px';
    ripple.style.top = (e.clientY - rect.top - d / 2) + 'px';
    btn.appendChild(ripple);
    ripple.addEventListener('animationend', function () { ripple.remove(); });
  });

  /* --- Selected voting option ------------------------------------------------ */
  function initVoteOptions(root) {
    (root || document).querySelectorAll('.vote-option input[type="radio"]').forEach(function (input) {
      if (input.dataset.optBound) return;
      input.dataset.optBound = '1';
      input.addEventListener('change', function () {
        var fieldset = input.closest('fieldset');
        if (!fieldset) return;
        fieldset.querySelectorAll('.vote-option').forEach(function (label) {
          label.classList.toggle('is-selected', label.querySelector('input:checked') !== null);
        });
      });
      if (input.checked) input.dispatchEvent(new Event('change'));
    });
  }

  /* --- Boot ------------------------------------------------------------------ */
  function initAll(root) {
    initReveal(root);
    initTilt(root);
    initVoteOptions(root);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { initAll(document); });
  } else {
    initAll(document);
  }

  /* HTMX swaps (vote -> results, live result refresh) re-run the inits so
     newly swapped reveal/tilt/vote-option elements initialise too. */
  document.body.addEventListener('htmx:afterSwap', function (e) {
    initAll(e.target);
  });
})();
