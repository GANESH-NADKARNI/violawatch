/*
 * ViolaWatch — show the clear NUMBER PLATE picture inside the dashboard's Detail panel,
 * right under the PLATE box (where it says "Undetected").
 *
 * How it works (no changes to your dashboard code):
 *   - It looks at the rider snapshot the Detail panel is already showing
 *     (e.g. /api/images/no_helmet_UNKNOWN_..._123.jpg)
 *   - The backend saved the plate picture next to it as  ..._123_plate.jpg
 *   - It inserts that picture right under the PLATE box, and removes it when nothing is selected.
 *
 * Install: put this file in web/static/ and add ONE line before </body> in web/index.html:
 *     <script src="/static/plate_in_detail.js"></script>
 */
(function () {
  'use strict';
  var BOX_ID = 'vw-plate-box';
  var POLL_MS = window.__VW_POLL_MS || 400;

  // Looks like a table header row (3+ short, ALL-CAPS cells side by side, e.g. "# | VIOLATION | PLATE | TIME")
  function isHeaderCell(el) {
    var parent = el.parentElement;
    if (!parent || parent.children.length < 3) return false;
    for (var i = 0; i < parent.children.length; i++) {
      var k = parent.children[i];
      var t = (k.textContent || '').trim();
      if (k.children.length || t.length > 14 || t !== t.toUpperCase()) return false;
    }
    return true;
  }

  // A leaf element whose text is just "PLATE" (ignores things like the placeholder "Search plate...")
  function findPlateLabel(root) {
    var els = root.querySelectorAll('div,span,label,p,small,h4,h5,h6,dt,td,th');
    for (var i = 0; i < els.length; i++) {
      var e = els[i];
      if (e.children.length === 0 && !e.closest('#' + BOX_ID) && !isHeaderCell(e)) {
        var t = (e.textContent || '').trim().replace(/[:\uFF1A]\s*$/, '').toUpperCase();
        if (t === 'PLATE') return e;
      }
    }
    return null;
  }

  // The Detail panel's snapshot (not our own picture, not the live camera frame)
  function findSnapshot() {
    var imgs = document.querySelectorAll('img[src*="/api/images/"]');
    for (var i = 0; i < imgs.length; i++) {
      if (!imgs[i].closest('#' + BOX_ID) && !/_plate\.jpe?g/i.test(imgs[i].src)) return imgs[i];
    }
    return null;
  }

  function plateUrlFor(snap) {
    var src = snap.src.split('?')[0];
    if (!/\.jpe?g$/i.test(src)) return '';
    return src.replace(/\.jpe?g$/i, '_plate.jpg');
  }

  function makeBox() {
    var box = document.createElement('div');
    box.id = BOX_ID;
    box.style.cssText = 'margin:8px 0 12px 0;border:1px solid #1e2a3a;border-radius:8px;overflow:hidden;background:#000;';
    var img = document.createElement('img');
    img.alt = 'number plate';
    img.title = 'Click to open full size';
    img.style.cssText = 'width:100%;display:block;cursor:zoom-in;';
    img.addEventListener('click', function () { window.open(img.src, '_blank'); });
    img.addEventListener('load', function () { update(); });          // hide "Undetected" as soon as the picture is there
    img.addEventListener('error', function () {
      box.dataset.failed = '1';
      img.style.display = 'none';
      cap.textContent = 'No plate picture for this record (made before this feature).';
    });
    var cap = document.createElement('div');
    cap.style.cssText = 'font:11px/1.4 monospace;color:#7d8da3;padding:5px 8px;letter-spacing:.3px;';
    cap.textContent = 'number plate (enhanced \u2014 click to enlarge)';
    box._img = img; box._cap = cap;
    box.appendChild(img); box.appendChild(cap);
    return box;
  }

  function update() {
    try {
      var box = document.getElementById(BOX_ID);
      var snap = findSnapshot();
      if (!snap) { if (box) box.remove(); return; }       // nothing selected

      var url = plateUrlFor(snap);
      if (!url) { if (box) box.remove(); return; }
      if (!box) box = makeBox();

      // Find the PLATE label inside the smallest container that also holds the snapshot
      var label = null;
      var anc = snap.parentElement;
      for (var depth = 0; anc && !label && depth < 6; depth++, anc = anc.parentElement) label = findPlateLabel(anc);   // stay near the snapshot
      var anchor = label ? (label.nextElementSibling || (label.parentElement && label.parentElement.nextElementSibling) || label)
                         : snap.parentElement;               // fallback: right under the snapshot
      if (box.previousElementSibling !== anchor) anchor.insertAdjacentElement('afterend', box);

      // When the plate PICTURE is showing, don't also say "Undetected" in the PLATE box.
      // (If the text was read, e.g. KA22EY4541, it is left alone. If the picture is missing, "Undetected" stays.)
      var valueBox = (label && anchor !== label) ? anchor : null;
      if (valueBox) {
        var picLoaded = box.dataset.failed !== '1' && box._img.style.display !== 'none' &&
                        box._img.complete && box._img.naturalWidth > 0;
        var isUndetected = /^undetected$/i.test((valueBox.textContent || '').trim());
        valueBox.style.display = (picLoaded && isUndetected) ? 'none' : '';
      }

      if (box.dataset.src !== url) {                         // only touch the picture when the record changes
        box.dataset.src = url; box.dataset.failed = '';
        box._img.style.display = 'block';
        box._cap.textContent = 'number plate (enhanced \u2014 click to enlarge)';
        box._img.src = url;
      }
    } catch (e) { /* never break the dashboard */ }
  }

  setInterval(update, POLL_MS);
  update();
})();