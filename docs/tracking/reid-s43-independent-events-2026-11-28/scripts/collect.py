from discover import *
import runpy
events={
'E2': [3000,'B6.1',[[3006+5/6,294,71,'during'],[3016,283,104,'primary']]],
'E3': [3600,'A8.4',[[3616,142,149,'during'],[3618,143,142,'primary'],[3628,144,141,'later']]],
'E4': [3600,'A8.5',[[3706,246,166,'during'],[3715,266,149,'primary']]],
'E5': [3600,'A10.2',[[3665,55,171,'during'],[3666,55,171,'primary']]],
'E7': [3000,'B9.1',[[3029,285,89,'during'],[3033,285,89,'primary']]]}
(W/'events_locked.json').write_text(json.dumps(events,indent=2))
snap=W/'snapshot';sys.path[:0]=[str(snap),str(R/'outputs/tracking_dependencies')]
import torch,transformers
devices=[torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())]
idx=[i for i,n in enumerate(devices) if n=='AMD Radeon RX 7900 XT'];assert len(idx)==1
torch.cuda.set_device(idx[0]);dev='cuda:'+str(idx[0])
print(dev,devices,torch.__version__,transformers.__version__,flush=True)
for k in [3000,3600]:
 es=[v for v in events.values() if v[0]==k]
 times=sorted({x[0] for g,u,ls in es for x in ls})
 sys.argv=['tools.evaluate_recovery',str(ar(groups[k])),'--missing',*[v[1] for v in es],'--times',*map(str,times),'--device',dev,'--output-dir',str(snap/'outputs'/str(k))]
 runpy.run_module('tools.evaluate_recovery',run_name='__main__')
