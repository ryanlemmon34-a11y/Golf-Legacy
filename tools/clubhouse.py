"""Shared offline presentation. All facts and links come from committed observer data."""
from html import escape
from urllib.parse import quote

MARK = """<svg width="32" height="34" viewBox="0 0 32 34" aria-hidden="true">
<ellipse cx="15" cy="27" rx="13" ry="4" stroke="#a5c3a0" stroke-width="2" fill="none"/>
<path d="M14 27V3" stroke="white" stroke-width="2"/><path fill="#f5c55f" d="M15 3L31 8 15 14Z"/></svg>"""


def landscape():
    """Original vector course panorama. Scales without a download or external fonts."""
    trees = ''.join(f'<use href="#pine" transform="translate({i*19} {124+(i*31)%17}) scale({.25+(i*17%11)/23})"/>'
                    for i in range(55) if i < 31 or i > 45)
    return '''<svg class="course-art" aria-hidden="true" viewBox="0 0 1000 230" preserveAspectRatio="xMaxYMid slice">
    <defs><linearGradient id="sky" x2="0" y2="1"><stop stop-color="#8dc3b6"/><stop offset=".65" stop-color="#ffe1a0"/></linearGradient>
    <g id="pine"><path d="M0 0V-68" stroke="#16483f" stroke-width="5"/><path fill="#16483f" d="M0 -100L-17 -55H-10L-25 -34H-15L-31 -11H31L15 -34H25L10 -55H17Z"/></g></defs>
    <path fill="url(#sky)" d="M0 0H1000V230H0Z"/><circle cx="697" cy="75" r="42" fill="#ffefbc"/>
    <path fill="#88ab95" d="M0 99L380 16 616 96 680 83 780 104 932 37 1000 73V200H0Z"/>
    <path fill="#568e7c" d="M0 91Q350 -4 677 119Q820 65 1000 80V200H0Z"/>
    ''' + trees + '''<path fill="#639164" d="M0 115Q550 85 730 151Q869 117 1000 134V230H0Z"/>
    <path fill="#95bc6b" d="M200 230Q810 146 602 126Q758 130 718 152L1000 160V230Z"/>
    <path fill="#ecd9a0" d="M691 185Q717 165 779 174Q788 182 750 181T691 185"/>
    <path fill="#bad577" d="M680 165Q819 123 980 162Q733 188 680 165"/>
    <path stroke="#143e36" stroke-width="3" d="M815 161V55"/><path fill="#e54d30" d="M816 55L866 68 816 84Z"/>
    <path fill="#205846" d="M0 208Q520 150 747 215L1000 169V230H0Z"/>
    <use href="#pine" transform="translate(965 196) scale(1.8)"/><use href="#pine" transform="translate(913 199) scale(1.1)"/>
    <path fill="#103d35" d="M0 201Q740 258 1000 180V230H0Z"/></svg>'''


def feature(kicker, title, detail, links=''):
    return (f'<section class="feature">{landscape()}<div><small>{escape(kicker)}</small>'
            f'<h2>{escape(title)}</h2><p>{escape(detail)}</p>{links}</div></section>')


def dashboard(live, tours):
    week = live.cursor['week']
    upcoming = sorted((e for e in live.schedule if e['week'] >= week and e['status'] != 'played'),
                      key=lambda e: (e['week'], e['tier'], e['name']))
    major = next((e for e in upcoming if e['tier'] == 0), None)
    topic = ('Major week' if major and major['week'] == week else 'Next major') if major else 'Season finish'
    title = major['name'] if major else 'The closing weeks'
    detail = (f"Week {major['week']}   ·   {major['city']}, {major['country']}" if major else
              f'{len(upcoming)} events remaining on the calendar')
    links = '<a href="/calendar">Calendar →</a> <a href="/records">Record Book →</a>'
    out = feature(f"{live.cursor['year']}   /   Week {week}   /   {topic}", title, detail, links)
    if upcoming:
        first = upcoming[0]['week']
        out += f'<h2>On tour <span class="muted">/ Week {first}</span></h2><div class="fixtures">'
        for event in [e for e in upcoming if e['week'] == first][:4]:
            out += (f'<a href="/series/{quote(event["series"])}"><small>{escape(tours.get(event["tour"], {}).get("name", str(event["tour"]).replace("_"," ").title()))}</small>'
                    f'<strong>{escape(event["name"])}</strong>{escape(event["city"])}, {escape(event["country"])}</a>')
        out += '</div>'
    return out


SCRIPT = """<script>
(()=>{
 const menu=document.getElementById('menu'), nav=document.querySelector('.sidebar');
 function toggle(open){
   menu.setAttribute('aria-expanded',String(open));
   nav.classList.toggle('expanded',open);
 }
 menu.onclick=()=>toggle(!nav.classList.contains('expanded'));
 document.addEventListener('keydown',e=>{
   if(e.key==='Escape' && nav.classList.contains('expanded')){toggle(false);menu.focus()}
   if(e.key==='/'&&!e.ctrlKey&&!e.altKey&&!e.metaKey&&!e.target.closest('input,textarea,select,[contenteditable]')){
     const input=document.querySelector('.people-search input');
     if(input){e.preventDefault();input.focus()}
   }
 });
 const grid=document.querySelector('.planner-grid');
 if(!grid)return;
 const weeks=[...grid.querySelectorAll('.planner-week')];
 const bar=document.createElement('div');
 bar.className='draft';bar.setAttribute('aria-label','Weekly choices');
 grid.before(bar);
 const links=weeks.map((w,i)=>{
   w.id='draft-'+i;
   const link=document.createElement('a');link.href='#'+w.id;bar.append(link);return link;
 });
 function update(){
   weeks.forEach((w,i)=>{
     const r=w.querySelector('input[type=radio]:checked');
     const pick=r?.closest('.plan-option')?.querySelector('select');
     const label=pick?.selectedOptions[0]?.textContent.split(' · ')[0] ||
       ({work:'Work',rest:'Rest',train:'Train',event:'Tournament'}[r?.value]||'Choose activity');
     links[i].textContent=w.querySelector('legend').textContent+' · '+label;
     links[i].classList.toggle('incomplete',!r||(!!pick&&!pick.value));
   });
 }
 grid.addEventListener('change',e=>{
   if(e.target.matches('.plan-option select')){
     const radio=e.target.closest('.plan-option').querySelector('input[type=radio]');
     if(radio&&!radio.disabled)radio.checked=true;
   }
   update();
 });
 new MutationObserver(update).observe(grid,{attributes:true,subtree:true,attributeFilter:['checked','selected']});
 document.addEventListener('click',()=>setTimeout(update,0));
 update();
})();
</script>"""
