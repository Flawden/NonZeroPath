
(function(){
  const btn = document.getElementById('themeToggle');
  function current(){ return document.documentElement.getAttribute('data-theme') || 'light'; }
  function setTheme(t){ document.documentElement.setAttribute('data-theme', t); try{localStorage.setItem('nzp-theme', t);}catch(e){} }
  if(btn){ btn.addEventListener('click', function(){ setTheme(current()==='dark' ? 'light' : 'dark'); }); }
  // Confirm archive actions
  document.querySelectorAll('form[data-confirm]').forEach(f => {
    f.addEventListener('submit', function(e){
      const msg = f.getAttribute('data-confirm') || 'Подтвердите действие';
      if(!confirm(msg)) e.preventDefault();
    });
  });
})();

(function(){
  const grid = document.getElementById('programGrid');
  const cards = Array.from(document.querySelectorAll('.program-card[data-status][data-steps]'));
  if(!grid || !cards.length) return;
  const statusBoxes = Array.from(document.querySelectorAll('[data-program-filter="status"]'));
  const stepsRadios = Array.from(document.querySelectorAll('[data-program-filter="steps"]'));
  const count = document.getElementById('programCount');
  const noMatches = document.getElementById('noProgramMatches');
  const chip = document.getElementById('directionChip');
  const chipTitle = document.getElementById('directionChipTitle');
  const reset = document.getElementById('resetProgramFilters');
  const clearDirection = document.getElementById('clearDirectionFilter');
  const directions = Array.from(document.querySelectorAll('.direction-card[data-direction-id]'));

  function selectedDirection(){
    const raw = new URLSearchParams(window.location.search).get('direction') || '';
    return directions.some(d => d.dataset.directionId === raw) ? raw : '';
  }

  function stepsMode(){
    const checked = stepsRadios.find(r => r.checked);
    return checked ? checked.value : 'all';
  }

  function apply(){
    const statuses = new Set(statusBoxes.filter(b => b.checked).map(b => b.value));
    const mode = stepsMode();
    const direction = selectedDirection();
    let visible = 0;
    cards.forEach(card => {
      const statusOk = statuses.has(card.dataset.status || '');
      const total = Number(card.dataset.steps || 0);
      const stepsOk = mode === 'all' || (mode === 'has' ? total > 0 : total === 0);
      const directionOk = !direction || (card.dataset.directionId || '') === direction;
      const show = statusOk && stepsOk && directionOk;
      card.hidden = !show;
      if(show) visible += 1;
    });
    if(count) count.textContent = `Показано ${visible} из ${cards.length}`;
    if(noMatches) noMatches.hidden = visible !== 0;
    const selected = direction ? directions.find(d => d.dataset.directionId === direction) : null;
    directions.forEach(d => d.classList.toggle('selected', !!selected && d === selected));
    if(chip && chipTitle){
      chipTitle.textContent = selected ? (selected.dataset.directionTitle || '') : '';
      chip.hidden = !selected;
    }
  }

  statusBoxes.forEach(b => b.addEventListener('change', apply));
  stepsRadios.forEach(r => r.addEventListener('change', apply));
  if(reset) reset.addEventListener('click', function(){
    statusBoxes.forEach(b => { b.checked = true; });
    stepsRadios.forEach(r => { r.checked = r.value === 'all'; });
    const url = new URL(window.location.href);
    url.searchParams.delete('direction');
    url.hash = 'programs';
    window.history.replaceState({}, '', url.toString());
    apply();
    grid.scrollIntoView({behavior:'smooth', block:'start'});
  });
  if(clearDirection) clearDirection.addEventListener('click', function(e){
    e.preventDefault();
    const url = new URL(window.location.href);
    url.searchParams.delete('direction');
    url.hash = 'programs';
    window.history.replaceState({}, '', url.toString());
    apply();
  });
  window.addEventListener('popstate', apply);
  apply();
})();
