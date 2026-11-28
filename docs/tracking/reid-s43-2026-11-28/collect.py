from pathlib import Path
import os,sys,runpy,json
root=Path(os.environ['BENCH_REPO'])
out=Path(__file__).resolve().parent
snap=out/'snapshot'
sys.path[:0]=[str(snap),str(root/'outputs/tracking_dependencies')]
import torch,transformers
idx=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT']
assert len(idx)==1
torch.cuda.set_device(idx[0])
device='cuda:'+str(idx[0])
print('physical',torch.cuda.get_device_name(),device,torch.__version__,transformers.__version__,flush=True)
for folder,ids,times,label in [('frame_458b250a48ea',['A1'],['0','15','30','210','299'],'a1'),('frame_1afbbc55a210',['A8.1','A8.2','A8.3','A8.4','A8.5'],['3000','3001'],'a8')]:
    sys.argv=['tools.evaluate_recovery',str(root/'outputs/sam3_registration'/folder),'--missing',*ids,'--times',*times,'--device',device,'--output-dir',str(snap/'outputs'/label)]
    print('CLI',sys.argv,flush=True)
    runpy.run_module('tools.evaluate_recovery',run_name='__main__')
