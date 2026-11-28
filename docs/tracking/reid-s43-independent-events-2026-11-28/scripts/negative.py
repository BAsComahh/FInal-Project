from discover import *
import runpy,torch
s=(W/'collect.py').read_text(encoding='utf-8-sig')
pre=s[s.index("snap=W"):s.index("for k in [3000")]
ev=read(W/'events_locked.json')
ev['E1']=[2700,'A10.1',[[2712,160,140,'offboard']]]
(W/'events_final.json').write_text(json.dumps(ev,indent=2))
exec(pre)
sys.argv=['tools.evaluate_recovery',str(ar(groups[2700])),'--missing','A10.1','--times','2712','--device',dev,'--output-dir',str(snap/'outputs'/'2700')]
runpy.run_module('tools.evaluate_recovery',run_name='__main__')
