from inventory import *
cases={
1:([20],'Registered narrow white-tipped tray remains at drop site after both hands release.'),
2:([42],'Narrow strip lifted from beside blue marker, placed by the upper-right white unit.'),
3:([29],'Single blue marker transported from ruler enclosure to right of the green regiment.'),
4:([],'Red single-base figure moved to upper-left. It is visible, but #14 joins it to the adjacent long strip. No isolated instance.'),
5:([25],'Small green square moved under the right-hand long regiment. Separate visible single base.'),
6:([37],'Small marker moved from central group to bottom row left of center.'),
8:([3],'Right member of two gray units moved down to measured mark; black end and miniatures visible. Same game action across four recorded runs.'),
9:([6],'Wide double-ranked black/white tray moved from upper cluster to measured central mark.'),
10:([],'Small square directly above paired strips covered by head, visible at same spot immediately afterwards. No identifiable foreground in target area during search.'),
11:([28],'Left narrow strip of pair carried down below wide regiment; one representative for the joint move.'),
14:([18],'Pale narrow unit moved from upper-left to below terrain; before neighboring wider tray is relocated.'),
15:([2],'Distinct subsequent handling of the wide white unit below the former strip; visible behind fingers.'),
17:([12],'Separate narrow red unit moved from below the left red square to its left.'),
19:([45],'Small green square from below center-right tray placed directly below the forward large tray. #5 joins two units.'),
20:([15],'Right of two narrow strips picked up and placed diagonally below lake, with opposite strip left in place.'),
21:([33],'Pale strip moved away from upper-left terrain to lower-left rank. Separate handling nearly 1000 seconds after #14.'),
22:([3],'Wide silver tray moved from left terrain to left fighting line after narrow strip already moved.'),
23:([],'Small red single-base figure moved after the wide silver tray. #7 joins it to the red infantry in front and misses its base; #26 joins more units. No independent usable tray.'),
26:([39],'Left tray of pair with black figures on gray base moved from central rear to contact front, paired handling represented once.'),
27:([13],'Distinct blue marker by ruler, overhead occlusion clears; visible at same location.'),
28:([67],'Right-side narrow black/white strip moved down and left to green tray.')}
exclude={7:'Registered square taken away; destination and on-board identity unconfirmed.',12:'Other member of same paired carry as 11.',13:'Last tracker location shows a blue token; registered B1.1 is a brown/dark token. Cannot identify this trigger independently.',16:'Same pale strip and relocation as 14, no distinct new physical action verified.',18:'Same narrow red at same landing site as 17, no independent new action verified.',24:'One of nearly identical narrow dark trays; cannot trace to a unique destination through intervening handling.',25:'Large identity jump from original registration; red single token cannot be independently associated through the gap.',29:'Same narrow strip and landing site as 28, no distinct manipulation after arrival.'}
save(W/'gt_locked.json',{str(k):dict(gt=a,basis=b) for k,(a,b) in cases.items()})
save(W/'excluded.json',exclude)
print('locked',len(cases),'excluded',len(exclude))
