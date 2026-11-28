from discover import *
items={
'E1_offboard':([],[],[], 'Board-empty query after A10.1 visibly crossed the lower working-frame boundary. Later re-entry not assigned an ID.'),
'E2_during':([26],[],[38],'Blurred narrow B6.1 in continuous transit, clipped by right edge. #38 visually similar B7.1, different registration type.'),
'E2_primary':([7],[],[38],'Released at right below B9.1. #38 B7.1 is similar shape but different catalog type.'),
'E3_during':([14],[],[19],'A8.4 being moved upwards, lower edge occluded. Other A8.5 still at registered site.'),
'E3_primary':([11],[],[21],'A8.4 first clear beside long central tray. A8.5 at registered site.'),
'E3_later':([57],[],[21],'Same A8.4 adjusted again and visibly angled. Do not count as a second event.'),
'E4_during':([9],[],[5],'Visible upper part of A8.5 matches moving tray; #18 mostly ruler and speckles. A8.4 remains left.'),
'E4_primary':([19],[],[9],'A8.5 at new location below narrow tray. A8.4 confirmed at E3 destination.'),
'E5_during':([65],[],[62,67],'A10.2 clipped by hand and ruler but distinctive main green base and tail are connected. A10.1 duplicate overlapping masks.'),
'E5_primary':([27],[],[63],'A10.2 same site, after ruler clears; A10.1 at right.'),
'E7_during':([],[10,33],[5],'B9.1 is mostly behind forearm; both nearly identical masks show narrow side strips. Report fragment-only separately under both definitions. No usable tray extent.'),
'E7_primary':([42],[],[5],'B9.1 stationary and visible after forearm clears. Independently registered B9.2 still upper left.')
}
(W/'gt_locked.json').write_text(json.dumps({k:dict(accepted=a,fragment_only=f,distractors=d,basis=b) for k,(a,f,d,b) in items.items()},indent=2))
print('locked',len(items))
