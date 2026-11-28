from sequence import *
import runpy
s=(W/'sequence.py').read_text(encoding='utf-8-sig')
s=s[s.index("if __name__"):]
plan={'E7':(3000,(250,45,300,115),list(range(3024,3039))+[3040]),'E2detail':(3000,(258,16,300,114),[3006+i/6 for i in range(16)])}
exec(s)
