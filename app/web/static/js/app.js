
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
