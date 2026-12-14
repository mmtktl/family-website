(() => {
  const root = document.querySelector('[data-library]');
  if (!root) return;
  const status = document.getElementById('library-save-status');
  const tooltip = document.getElementById('book-hover');
  const wall = root.querySelector('.library-wall');
  const collection = root.querySelector('.shelf-collection');
  const scale = document.getElementById('wall-scale');
  try { const saved=localStorage.getItem('library-wall-scale'); if(['compact','standard','wide'].includes(saved)) scale.value=saved; } catch (_) { /* Browser storage is optional. */ }
  collection.dataset.wallScale=scale.value;
  scale.addEventListener('change',()=>{collection.dataset.wallScale=scale.value;try{localStorage.setItem('library-wall-scale',scale.value);}catch(_){} hideTip();});
  let busy = false, drag = null;
  const hideTip = () => { tooltip.hidden = true; };
  root.addEventListener('click', event => {
    const trigger = event.target.closest('[data-open-dialog]');
    if (trigger) {
      hideTip();
      const dialog = document.getElementById(trigger.dataset.openDialog);
      if (!dialog) return;
      if (trigger.dataset.addShelf) dialog.querySelector('[name=shelf_id]').value = trigger.dataset.addShelf;
      if (trigger.dataset.addCase) dialog.querySelector('[name=bookcase_id]').value = trigger.dataset.addCase;
      const card = trigger.closest('[data-book-id]');
      if (card && dialog.querySelector('.move-shelf')) {
        dialog.querySelector('.move-shelf').value = card.closest('[data-drop-shelf]').dataset.dropShelf;
        dialog.querySelector('[name=position]').value = [...card.parentElement.querySelectorAll('[data-book-id]')].indexOf(card)+1;
      }
      dialog.showModal();
    }
    if (event.target.closest('[data-close-dialog]')) event.target.closest('dialog').close();
  });
  root.querySelectorAll('dialog').forEach(dialog => dialog.addEventListener('click', event => { if (event.target === dialog) { const r=dialog.getBoundingClientRect(); if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom) dialog.close(); } }));
  root.querySelectorAll('.book-cover-button').forEach(button => {
    function showTip(event) {
      if (event.pointerType === 'touch' || drag) return;
      const card=button.closest('[data-book-id]');
      tooltip.querySelector('.hover-copy>strong').textContent=card.dataset.title;
      tooltip.querySelector('.hover-author').textContent=card.dataset.author;
      tooltip.querySelector('.hover-rating').textContent=card.dataset.rating;
      tooltip.querySelector('p').textContent=card.dataset.summary || 'Open the book to add notes and see its details.';
      const cover=document.getElementById(button.dataset.openDialog).querySelector('.detail-cover').cloneNode(true);
      cover.querySelector('img')?.setAttribute('loading','eager');
      tooltip.querySelector('.hover-cover').replaceChildren(cover);
      tooltip.hidden=false;
      const r=button.getBoundingClientRect(), t=tooltip.getBoundingClientRect();
      tooltip.style.left=Math.max(12,Math.min(innerWidth-t.width-12,r.right+12))+'px';
      tooltip.style.top=Math.max(12,Math.min(innerHeight-t.height-12,r.top))+'px';
    }
    button.addEventListener('pointerenter',showTip);
    button.addEventListener('focus',showTip);
    button.addEventListener('blur',hideTip);
    button.addEventListener('pointerleave',hideTip);
  });
  document.addEventListener('scroll',hideTip,true);
  const layout = () => [...root.querySelectorAll('[data-shelf-id]')].map(s => ({id:s.dataset.shelfId,books:[...s.querySelectorAll('[data-book-id]')].map(b=>b.dataset.bookId)}));
  const restore = original => original.forEach(s => {const target=root.querySelector(`[data-drop-shelf="${s.id}"]`); s.books.forEach(id=>target.insertBefore(root.querySelector(`[data-book-id="${id}"]`),target.querySelector('.shelf-empty')));});
  function tidy() {
    root.querySelectorAll('[data-shelf-id]').forEach(s=>s.querySelector('.shelf-book-count').textContent=s.querySelectorAll('[data-book-id]').length+' books');
  }
  async function save(original) {
    busy=true; status.textContent='Saving your arrangement…';
    try {
      const response=await fetch(root.dataset.orderUrl,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':root.dataset.csrf},body:JSON.stringify({revision:root.dataset.revision,shelves:layout()})});
      if (!response.ok || response.redirected) throw new Error(response.status===409?'The library changed. Reload before arranging again.':'Could not save. Your previous order has been restored; reload if your session expired.');
      const data=await response.json(); root.dataset.revision=data.revision;
      root.querySelectorAll('input[name=revision]').forEach(input=>input.value=data.revision);
      tidy(); status.textContent='All changes saved';
    } catch (error) {restore(original);tidy();status.textContent=error.message;} finally {busy=false;}
  }
  root.addEventListener('pointerdown', event => {
    const handle=event.target.closest('.book-drag-handle');
    if (!handle || busy || event.button!==0) return;
    event.preventDefault(); hideTip(); handle.setPointerCapture(event.pointerId);
    drag={handle,id:event.pointerId,card:handle.closest('[data-book-id]'),x:event.clientX,y:event.clientY,original:layout(),active:false,ghost:null};
  });
  root.addEventListener('pointermove', event => {
    if (!drag || drag.id!==event.pointerId) return;
    if (!drag.active && Math.hypot(event.clientX-drag.x,event.clientY-drag.y)<8) return;
    event.preventDefault();
    if (!drag.active) {drag.active=true;drag.card.classList.add('is-dragging');drag.ghost=drag.card.cloneNode(true);drag.ghost.removeAttribute('data-book-id');drag.ghost.classList.remove('is-dragging');drag.ghost.classList.add('book-drag-ghost');drag.ghost.setAttribute('aria-hidden','true');document.body.appendChild(drag.ghost);}
    drag.ghost.style.left=(event.clientX-25)+'px';drag.ghost.style.top=(event.clientY-150)+'px';
    const wallRect=wall.getBoundingClientRect();
    if(event.clientX<wallRect.left+32) wall.scrollLeft-=14;
    if(event.clientX>Math.min(innerWidth,wallRect.right)-32) wall.scrollLeft+=14;
    root.querySelectorAll('.drag-over').forEach(el=>el.classList.remove('drag-over'));
    const under=document.elementFromPoint(event.clientX,event.clientY);
    const target=under?.closest('[data-drop-shelf]');
    if(target) {
      target.classList.add('drag-over');
      const rect=target.getBoundingClientRect();
      if(event.clientX<rect.left+35) target.scrollLeft-=14;
      if(event.clientX>rect.right-35) target.scrollLeft+=14;
      const candidates=[...target.querySelectorAll('[data-book-id]')].filter(el=>el!==drag.card);
      const before=candidates.find(el=>event.clientX<el.getBoundingClientRect().left+el.getBoundingClientRect().width/2);
      target.insertBefore(drag.card,before||target.querySelector('.shelf-empty'));
      // Reparenting can release capture on touch browsers. Keep the gesture
      // attached to the handle after moving it between shelves.
      drag.handle.setPointerCapture(drag.id);
    }
    if(event.clientY<70) window.scrollBy(0,-14);
    if(event.clientY>innerHeight-70) window.scrollBy(0,14);
  },{passive:false});
  function finish(event,cancelled=false) {
    if(!drag||drag.id!==event.pointerId)return;
    const done=drag;drag=null;done.card.classList.remove('is-dragging');done.ghost?.remove();
    root.querySelectorAll('.drag-over').forEach(el=>el.classList.remove('drag-over'));
    if(done.handle.hasPointerCapture(event.pointerId))done.handle.releasePointerCapture(event.pointerId);
    if(cancelled){restore(done.original);return;}
    if(done.active && JSON.stringify(done.original)!==JSON.stringify(layout())) save(done.original);
  }
  root.addEventListener('pointerup',event=>finish(event));
  root.addEventListener('pointercancel',event=>finish(event,true));
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&drag)finish({pointerId:drag.id},true);});
})();
