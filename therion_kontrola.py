#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lokální kontrola Therion TH2. Spuštění: py therion_kontrola.py "D:\\Jeskyne"""
import argparse, json, math, os, re, shutil, threading, webbrowser, hashlib
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from kontrola_th2_smycek_v6 import flatten, detect, dist
from wall_orientation import inspect as inspect_wall_contours, trace

SKIP={'data','_therion_zalohy','záloha','zaloha','zálohy','zalohy','backup'}
CLOSURE_TYPES={'chimney','pit','border','rock-border'}
ROOT=None
CACHE={}
TOL=0.15
NEAR=1.0

def bezier_loop_proposal(points):
    """Suggest a minimally blended, self-intersection-free cubic with fixed endpoints.

    Blend handles towards the straight chord. This is a geometric proposal, not
    a guarantee of matching the original hand-drawn wall.
    """
    p0, c1, c2, p3 = points
    chord1=[p0[k]+(p3[k]-p0[k])/3 for k in range(2)]
    chord2=[p0[k]+2*(p3[k]-p0[k])/3 for k in range(2)]
    if dist(p0,p3)<1e-8:
        return None  # closed/collapsed cubic: handled as duplicate, not a loop fix
    for step in range(1,21):
        alpha=step/20
        h1=[(1-alpha)*c1[k]+alpha*chord1[k] for k in range(2)]
        h2=[(1-alpha)*c2[k]+alpha*chord2[k] for k in range(2)]
        proposal=[list(p0),h1,h2,list(p3)]
        if not detect(flatten(tuple(proposal),TOL)):
            # Margin of a full extra step avoids numerical grazing.
            if step<20:
                alpha=min(1,(step+1)/20)
                h1=[(1-alpha)*c1[k]+alpha*chord1[k] for k in range(2)]
                h2=[(1-alpha)*c2[k]+alpha*chord2[k] for k in range(2)]
                proposal=[list(p0),h1,h2,list(p3)]
            if detect(flatten(tuple(proposal),TOL)):
                return None
            return proposal
    return None

def options_signature(shape, merging=False):
    """Return canonical line attributes or None for ambiguous headers.

    Every -option must have one value. We intentionally reject standalone
    switches and uncommon syntaxes rather than guessing their meaning.
    """
    tokens=shape['header'].split()
    if len(tokens)<2 or tokens[0]!='line' or shape['id']:
        return None
    opts=tokens[2:]
    if len(opts)%2: return None
    result={}
    for i in range(0,len(opts),2):
        key,val=opts[i:i+2]
        if not key.startswith('-') or val.startswith('-') or key in result or key=='-id':
            return None
        if not (merging and shape['type']=='wall' and key=='-subtype'):
            result[key]=val
    return (shape['type'], tuple(sorted(result.items())))

def point_groups(shape, source_lines, allow_subtype=False):
    """Read geometry and supported point attributes without losing their owner.

    altitude and smooth directives following an anchor belong to that anchor.
    Preserve original spelling, indentation and line endings on merge.
    """
    if shape['end'] is None or shape['id'] or '#' in source_lines[shape['start']-1]:
        return None, 'ID nebo komentář v hlavičce'
    groups=[]
    for row,line in enumerate(source_lines[shape['start']:shape['end']-1],shape['start']+1):
        tokens=line.strip().split()
        if '#' in line or not tokens:
            return None,f'ř. {row}: komentář nebo prázdný řádek'
        if tokens[0] in ('smooth','altitude') or (allow_subtype and tokens[0]=='subtype'):
            if tokens[0]=='subtype' and len(tokens)!=2:
                return None,f'ř. {row}: nepodporovaný subtype'
            if not groups:return None,f'ř. {row}: atribut před prvním bodem'
            if tokens[0]=='smooth' and tokens[1:] not in (['on'],['off']):
                return None,f'ř. {row}: nepodporovaný smooth'
            if tokens[0]=='altitude' and len(tokens)<2:
                return None,f'ř. {row}: altitude bez hodnoty'
            if any(t[0]==tokens[0] for t in groups[-1]['attrs']):
                return None,f'ř. {row}: opakovaný atribut {tokens[0]}'
            groups[-1]['attrs'].append((tokens[0],line,tuple(tokens[1:])))
            continue
        if len(tokens) not in (2,6) or (not groups and len(tokens)!=2):
            return None,f'ř. {row}: nepodporovaná direktiva'
        try:[float(x) for x in tokens]
        except ValueError:return None,f'ř. {row}: neplatné souřadnice'
        groups.append({'coord':line,'tokens':tokens,'attrs':[]})
    if len(groups)!=len(shape['nodes']) or len(groups)<2:
        return None,'neúplná geometrie'
    return groups,None

def merge_body_info(shape, source_lines):
    groups,error=point_groups(shape,source_lines,allow_subtype=shape['type']=='wall')
    if groups is None:return None,error
    return {'groups':groups,
            'first_anchor_smooth':any(a[0]=='smooth' for a in groups[0]['attrs'])},None

def joining_attributes(a,b,source_lines):
    """Return join-anchor attributes retained exactly once, or unsafe reason."""
    ga,ea=point_groups(a,source_lines,allow_subtype=a['type']=='wall')
    gb,eb=point_groups(b,source_lines,allow_subtype=b['type']=='wall')
    if ga is None or gb is None:return None,ea or eb
    left={k:(raw,val) for k,raw,val in ga[-1]['attrs']}
    right={k:(raw,val) for k,raw,val in gb[0]['attrs']}
    if 'smooth' in right:
        return None,'smooth na prvním bodu druhé čáry vyžaduje ruční kontrolu'
    # Altitude belongs to the same exact node after the join. Do not discard it.
    if 'altitude' in right and a['nodes'][-1]['p']!=b['nodes'][0]['p']:
        return None,'altitude na počátku druhé čáry: blízké body nemají shodné souřadnice'
    if 'altitude' in left and 'altitude' in right and left['altitude'][1]!=right['altitude'][1]:
        return None,'rozdílné altitude na společném bodu: '+str(left['altitude'][1])+' / '+str(right['altitude'][1])
    extra=[]
    if 'altitude' in right and 'altitude' not in left:
        extra.append(right['altitude'][0])
    if a['type']==b['type']=='wall' and options_signature(a) and options_signature(b):
        left_subtype=dict(options_signature(a)[1]).get('-subtype','bedrock')
        for group in ga[:-1]:
            left_subtype=next((val[0] for key,raw,val in group['attrs'] if key=='subtype'),left_subtype)
        right_default=dict(options_signature(b)[1]).get('-subtype','bedrock')
        right_subtype=right.get('subtype')
        value=right_subtype[1][0] if right_subtype else right_default
        if value!=left_subtype:
            newline='\r\n' if ga[-1]['coord'].endswith('\r\n') else '\n'
            extra.append(right_subtype[0] if right_subtype else '  subtype '+value+newline)
    return extra,None

def clean_merge_body(shape,source_lines):
    return merge_body_info(shape,source_lines)[0] is not None

def starts_with_unique_endpoint(a,b,items,near):
    """Reject touching any third endpoint; near joins must be uniquely closest."""
    end=a['nodes'][-1]['p'];start=b['nodes'][0]['p']
    for other in items:
        if other is a or other is b or not other['nodes']:continue
        if any(dist(end,p['p'])<=near or dist(start,p['p'])<=near
               for p in (other['nodes'][0],other['nodes'][-1])):
            return False
    return True

def merge_blockers(a, b, items, source_lines, near):
    """Independent, actionable reasons why this particular join is not writable."""
    issues=[]
    def add(msg):
        if msg not in issues: issues.append(msg)
    def opts(sh):
        toks=sh['header'].split()[2:]
        result={}
        if len(toks)%2: return None
        for i in range(0,len(toks),2):
            key,val=toks[i:i+2]
            if not key.startswith('-') or val.startswith('-') or key in result:return None
            result[key]=val
        return result
    if a['id']: add(f"První čára (ř. {a['start']}) obsahuje ID: {a['id']}")
    if b['id']: add(f"Druhá čára (ř. {b['start']}) obsahuje ID: {b['id']}")
    oa,ob=opts(a),opts(b)
    if oa is None: add(f"První čára (ř. {a['start']}): hlavička obsahuje nejednoznačné parametry")
    if ob is None: add(f"Druhá čára (ř. {b['start']}): hlavička obsahuje nejednoznačné parametry")
    if oa is not None and ob is not None:
        for key in sorted(oa.keys() | ob.keys()):
            va=oa.get(key,'(neuvedeno)');vb=ob.get(key,'(neuvedeno)')
            if key=='-subtype' and a['type']==b['type']=='wall':continue
            if va != vb: add(f"Rozdílný parametr {key}: čára ř. {a['start']} = {va}; čára ř. {b['start']} = {vb}")
    for label,sh in (("První",a),("Druhá",b)):
        if not clean_merge_body(sh,source_lines):
            rows=source_lines[sh['start']:sh['end']-1] if sh['end'] else []
            extra=[]
            for offset,line in enumerate(rows,sh['start']+1):
                raw=line.strip()
                if not raw: extra.append(f"ř. {offset}: prázdný řádek");continue
                tokens=raw.split('#',1)[0].split()
                valid=len(tokens) in (2,6) and all(re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?',t) for t in tokens)
                if not valid or '#' in line: extra.append(f"ř. {offset}: {raw[:60]}")
            if '#' in source_lines[sh['start']-1]:extra.insert(0,'komentář v hlavičce')
            info,error=merge_body_info(sh,source_lines)
            if not extra:extra=[error or 'neplatná nebo neúplná geometrie']
            add(f"{label} čára (ř. {sh['start']}): nepodporovaný obsah uvnitř line – "+'; '.join(extra[:3]))
    added_attrs,join_error=joining_attributes(a,b,source_lines)
    if join_error:add(f"Napojovací bod: {join_error}")
    next_body,error=merge_body_info(b,source_lines)
    if next_body and next_body['first_anchor_smooth']:
        add(f"Druhá čára (ř. {b['start']}): smooth u prvního bodu by při sloučení změnil význam napojení")
    if not starts_with_unique_endpoint(a,b,items,near):
        end=a['nodes'][-1]['p']; start=b['nodes'][0]['p']
        colliders=[]
        for other in items:
            if other is a or other is b or not other['nodes']: continue
            if any(dist(end,node['p'])<=near or dist(start,node['p'])<=near for node in (other['nodes'][0],other['nodes'][-1])):
                colliders.append(str(other['start']))
        add('Rozvětvení nebo další blízká čára v místě návaznosti'+(f" (řádky začátků: {', '.join(colliders[:8])})" if colliders else ''))
    return issues

REVERSE_TYPES={'wall','slope','pit','chimney','floor-step'}

def reverse_body(shape, source_lines, orientation=False):
    """Reversible, coordinate-exact geometry. Reject ambiguous directives.

    A smooth directive after an anchor belongs to that anchor, so its value
    moves with the anchor in the reversed sequence. A trailing smooth directive
    on the old first anchor would be unsafe at the new final anchor if omitted.
    """
    if shape['type'] not in REVERSE_TYPES or shape['id'] or (shape['close'] and not orientation):
        raise ValueError('Nepodporovaný typ, ID nebo uzavřená čára')
    if not orientation and '-reverse on' not in shape['header'].split('#')[0]:
        raise ValueError('Obrácení se povoluje jen pro explicitní -reverse on')
    if '#' in source_lines[shape['start']-1]:
        raise ValueError('Nejednoznačná hlavička')
    if options_signature(shape) is None:
        raise ValueError('Nepodporované parametry hlavičky')
    if len(shape['nodes'])<2 or (shape['nodes'][0]['p']==shape['nodes'][-1]['p'] and not (orientation and shape['close'])):
        raise ValueError('Uzavřená nebo příliš krátká čára')
    groups,error=point_groups(shape,source_lines,allow_subtype=orientation)
    if groups is None:raise ValueError(error)
    anchors=[{'tokens':g['tokens'], 'attrs':g['attrs'],
              'smooth':next((val[0] for key,raw,val in g['attrs'] if key=='smooth'),None)} for g in groups]
    # Interpreting smooth is ambiguous at the new initial/final anchor.
    # Internal smooth can be moved with its anchor, preserving its value.
    # The explicit closing anchor doubles the start point. Keep smooth off
    # at that closing anchor when both adjacent cubic handles meet the seam.
    first, last = shape['segments'][0], shape['segments'][-1]
    seam = first['points'][0]
    preserve_seam_smooth = (
        orientation and shape['close'] and not anchors[0]['smooth']
        and anchors[-1]['smooth'] == 'off'
        and first['kind'] == last['kind'] == 'bezier'
        and first['points'][1] == last['points'][-2] == last['points'][-1] == seam
    )
    # An open curve can keep smooth off on the same endpoint after reversal
    # when each marked endpoint already has a coincident cubic handle.
    open_endpoint_smooth = (
        not shape['close']
        and (not anchors[0]['smooth'] or (
            anchors[0]['smooth']=='off' and first['kind']=='bezier'
            and first['points'][0]==first['points'][1]))
        and (not anchors[-1]['smooth'] or (
            anchors[-1]['smooth']=='off' and last['kind']=='bezier'
            and last['points'][-2]==last['points'][-1]))
    )
    if (anchors[0]['smooth'] or anchors[-1]['smooth']) and not (preserve_seam_smooth or open_endpoint_smooth):
        raise ValueError('smooth na krajním bodu vyžaduje ruční kontrolu')
    indent='  '
    newline='\r\n' if source_lines[shape['start']-1].endswith('\r\n') else '\n'
    lines=[indent+' '.join(anchors[-1]['tokens'][-2:])+newline]
    default_subtype=dict(options_signature(shape)[1]).get('-subtype','bedrock')
    segment_subtypes=[]
    active_subtype=default_subtype
    for anchor in anchors:
        active_subtype=next((val[0] for key,raw,val in anchor['attrs'] if key=='subtype'),active_subtype)
        segment_subtypes.append(active_subtype)
    output_subtype=default_subtype
    def add_attributes(index, segment):
        nonlocal output_subtype
        lines.extend(raw for key,raw,val in anchors[index]['attrs']
                     if key != 'subtype' and not (
                         preserve_seam_smooth and index == len(anchors)-1 and key == 'smooth'))
        if preserve_seam_smooth and index == 0:
            lines.extend(raw for key,raw,val in anchors[-1]['attrs'] if key == 'smooth')
        if orientation and segment is not None and segment_subtypes[segment]!=output_subtype:
            output_subtype=segment_subtypes[segment]
            lines.append(indent+'subtype '+output_subtype+newline)

    add_attributes(len(anchors)-1,len(anchors)-2)
    for i in range(len(anchors)-2,-1,-1):
        old=anchors[i+1]['tokens']
        if len(old)==6:
            toks=old[2:4]+old[0:2]+anchors[i]['tokens'][-2:]
        else:
            toks=anchors[i]['tokens'][-2:]
        lines.append(indent+' '.join(toks)+newline)
        add_attributes(i,i-1 if i else (len(anchors)-1 if shape['close'] else None))
    # Ensure reversibility of all geometric segments with no tolerance loss.
    old_segments=shape['segments']
    expected=[]
    for seg in reversed(old_segments):
        expected.append(list(reversed(seg['points'])))
    cursor=anchors[-1]['tokens'][-2:]
    parsed=[]
    for line in lines[1:]:
        toks=line.split()
        if toks[:1] in (['smooth'],['altitude'],['subtype']):continue
        pts=[cursor,toks[-2:]] if len(toks)==2 else [cursor,toks[:2],toks[2:4],toks[-2:]]
        parsed.append(pts);cursor=toks[-2:]
    if len(parsed)!=len(expected) or any(
        [[float(z) for z in pt] for pt in actual] != prior
        for actual,prior in zip(parsed,expected)):
        raise ValueError('Ověření geometrické ekvivalence selhalo')
    return lines

def reversed_header(shape, source_lines):
    header=source_lines[shape['start']-1]
    base,sep,comment=header.partition('#')
    if sep:raise ValueError('Komentář v hlavičce')
    new=re.sub(r'(?<!\S)-reverse\s+on(?=\s|$)', '',base.rstrip('\r\n'),count=1)
    if new==base.rstrip('\r\n'):raise ValueError('Chybí -reverse on')
    return new.rstrip()+('\r\n' if header.endswith('\r\n') else '\n')

def find_reversals(path, shapes, source_lines):
    results=[]
    for sh in shapes:
        if sh['type'] not in REVERSE_TYPES or '-reverse on' not in sh['header'] or sh['end'] is None:
            continue
        try:
            reverse_body(sh,source_lines)
            reversed_header(sh,source_lines)
            safe=True;reason='Lze obrátit geometrii a odstranit -reverse on; potom znovu prohledej návaznosti.'
        except ValueError as exc:
            safe=False;reason='Obrácení jen ke kontrole: '+str(exc)
        results.append({'id':hashlib.sha1(f'{path}:{sh["start"]}:reverse'.encode()).hexdigest()[:16],
            'file':str(path.relative_to(ROOT)),'scrap':sh['scrap'],'type':sh['type'],
            'line_id':sh['id'],'start':sh['start'],'row':sh['start'],
            'first_row':None,'kind':'reverse','x':sh['nodes'][0]['p'][0] if sh['nodes'] else 0,
            'y':sh['nodes'][0]['p'][1] if sh['nodes'] else 0,'safe':safe,
            'reason':reason,'shape_key':sh['key'],'close_setting':sh['close_setting'],
            'endpoints_equal':False})
    return results

def find_wall_orientation(path, shapes, source_lines):
    """Offer explicit approval for walls pointing outside a simple contour."""
    by_scrap={}
    for shape in shapes:
        if shape['type']!='wall' or shape['end'] is None or len(shape['nodes'])<2:
            continue
        header=shape['header']
        options=dict(re.findall(r"(-reverse|-outline|-close)\s+(\S+)",header))
        if options.get('-outline')=='none':
            continue
        rows=[tuple(shape['nodes'][0]['p'])]
        rows.extend(tuple(value for point in seg['points'][1:] for value in point)
                    for seg in shape['segments'])
        by_scrap.setdefault(shape['scrap_index'],[]).append(
            (shape, options, trace(rows,shape['close'])))
    for group in by_scrap.values():
        reviewed,_=inspect_wall_contours([(sh['start'],opts,points) for sh,opts,points in group])
        shapes_by_line={sh['start']:(sh,opts) for sh,opts,_ in group}
        for item in reviewed:
            if item['status']!='review':
                continue
            sh,opts=shapes_by_line[item['line']]
            seam_preview = None
            safe=True
            reason='Volný prostor podle uzavřeného obrysu leží vpravo. Návrh fyzicky otočí body a Bézierovy úseky.'
            try:
                allowed={'-reverse','-outline','-close','-subtype','-visibility','-clip'}
                signature=options_signature(sh)
                if signature is None or set(dict(signature[1]))-allowed:
                    raise ValueError('hlavička obsahuje nejednoznačné nebo nepodporované atributy')
                reversed_body = reverse_body(sh,source_lines,orientation=True)
                if reversed_body[-1].strip() == 'smooth off' and source_lines[sh['end']-2].strip() == 'smooth off':
                    reason += ' Uzávěr i smooth off zůstávají na stejném bodě. Křivky mají shodný obrys.'
                    seam_preview = {
                        'before': ''.join(source_lines[sh['start']-1:sh['end']]),
                        'after': source_lines[sh['start']-1] + ''.join(reversed_body) + source_lines[sh['end']-1],
                    }
            except ValueError as exc:
                safe=False
                reason+=' Ruční kontrola: '+str(exc)
            x,y=sh['nodes'][0]['p']
            yield {'id':hashlib.sha1(f'{path}:{sh["start"]}:wall-orientation'.encode()).hexdigest()[:16],
                   'file':str(path.relative_to(ROOT)),'scrap':sh['scrap'],'type':'wall',
                   'line_id':sh['id'],'start':sh['start'],'row':sh['start'],'first_row':None,
                   'kind':'reverse','orientation':True,'seam_preview':seam_preview,'reverse_on':opts.get('-reverse')=='on',
                   'x':x,'y':y,'safe':safe,'reason':reason,'shape_key':sh['key'],
                   'close_setting':sh['close_setting'],'endpoints_equal':sh['nodes'][0]['p']==sh['nodes'][-1]['p']}


def parse_file(path):
    raw=path.read_bytes(); encoding='utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'
    try: text=raw.decode(encoding)
    except UnicodeDecodeError: encoding='cp1250';text=raw.decode(encoding)
    lines=text.splitlines(keepends=True)
    scrap=''; scrap_index=0; current=None; shapes=[]; findings=[]
    def endline():
        if current is None:return
        nodes=current['nodes'];seen={}
        for i,node in enumerate(nodes):
            key=tuple(node['p'])
            if key in seen:
                first=seen[key]
                if first==0 and i==len(nodes)-1: continue  # explicit closure handled separately
                prev=nodes[i-1] if i else None
                # A straight endpoint duplicate is a zero-length segment even if
                # the preceding point was curved. A repeated-end cubic can be
                # removed only if its entire loop is small.
                safe=(i>0 and first==i-1 and prev is not None and
                      (node['kind']=='straight' or
                       (node['kind']=='bezier' and
                        max(dist(node['p'],cp) for cp in current['segments'][i-1]['points'][1:3])<=30)))
                reason=('Překrývající se přímý bod (nulový úsek)' if safe and node['kind']=='straight'
                        else 'Malá Bézierova smyčka se shodnými konci' if safe
                        else 'Větší Bézierova smyčka nebo nesousedící duplicitní body')
                add(current,'dup',node['row'],key,first_row=nodes[first]['row'],safe=safe,reason=reason)
            else: seen[key]=i
        if len(nodes)>=2:
            a,b=nodes[0]['p'],nodes[-1]['p']
            if not current['close'] and a==b:
                add(current,'open',current['start'],a,safe=True,reason='První a poslední bod jsou shodné; nabídnout -close on (nesmazat obrys)')
        for seg in current['segments']:
            if seg['kind']=='bezier':
                poly=flatten(tuple(seg['points']),TOL)
                for hit in detect(poly):
                    proposal=bezier_loop_proposal(seg['points'])
                    add(current,'loop',seg['row'],hit,safe=bool(proposal),
                        reason='Návrh úpravy řídicích bodů – schválit po vizuální kontrole' if proposal else 'Automatický návrh nebyl nalezen',
                        proposed_points=proposal)
    def add(shape,kind,row,point,first_row=None,safe=False,reason="",proposed_points=None):
        index=len(findings)
        findings.append({'id':hashlib.sha1(f'{path}:{shape["start"]}:{kind}:{row}:{first_row}:{round(point[0],4)}:{round(point[1],4)}'.encode()).hexdigest()[:16],
                         'file':str(path.relative_to(ROOT)),'scrap':shape['scrap'],'type':shape['type'],'line_id':shape['id'],
                         'start':shape['start'],'row':row,'first_row':first_row,'kind':kind,'x':round(point[0],4),'y':round(point[1],4),
                         'safe':safe,'reason':reason,'proposed_points':proposed_points,'shape_key':shape['key'],
                         'close_setting':shape['close_setting'],'endpoints_equal':len(shape['nodes'])>1 and shape['nodes'][0]['p']==shape['nodes'][-1]['p'],
                         'first_point':shape['nodes'][0]['p'] if shape['nodes'] else None,'last_point':shape['nodes'][-1]['p'] if shape['nodes'] else None})
    for lineno,rawline in enumerate(lines,1):
        s=rawline.split('#',1)[0].strip();parts=s.split()
        if not parts:continue
        cmd=parts[0]
        if cmd=='line':
            endline()
            opts=parts[2:];line_id=opts[opts.index('-id')+1] if '-id' in opts and opts.index('-id')+1<len(opts) else ''
            close=any(opts[i:i+2]==['-close','on'] for i in range(len(opts)-1))
            current={'key':f'{path.relative_to(ROOT)}:{lineno}','start':lineno,'scrap':scrap,'scrap_index':scrap_index,'type':parts[1] if len(parts)>1 else '', 'id':line_id,'close':close,'close_setting':'on' if close else ('off' if '-close' in opts and 'off' in opts else 'auto'), 'nodes':[],'segments':[],'end':None,'header':s,'simple':True}
            shapes.append(current)
        elif cmd=='endline':current['end']=lineno;endline();current=None
        elif current is not None:
            if cmd=='-close' and len(parts)>1:current['close']=parts[1]=='on';current['close_setting']=parts[1];continue
            if cmd=='-id' and len(parts)>1:current['id']=parts[1];continue
            if len(parts) not in (2,6):
                if parts[:1]==['smooth'] and parts[1:] in (['on'],['off']):
                    continue
                current['simple']=False
                continue
            try: nums=[float(n) for n in parts]
            except ValueError:continue
            p=[nums[-2],nums[-1]];kind='bezier' if len(nums)==6 else 'straight'
            if current['nodes']:
                prev=current['nodes'][-1]['p']; pts=[prev,p] if kind=='straight' else [prev,nums[:2],nums[2:4],p]
                current['segments'].append({'kind':kind,'points':pts,'row':lineno})
            current['nodes'].append({'p':p,'row':lineno,'kind':kind})
        elif cmd=='scrap':scrap=parts[1] if len(parts)>1 else '';scrap_index+=1
        elif cmd=='endscrap':scrap=''
    endline()
    findings.extend(find_reversals(path,shapes,lines))
    findings.extend(find_wall_orientation(path,shapes,lines))
    findings.extend(find_joins(path,shapes,lines))
    findings.extend(find_chains(path,findings,shapes))
    return {'shapes':shapes,'findings':findings,'lines':lines,'encoding':encoding,'hash':hashlib.sha256(raw).hexdigest()}

def find_joins(path,shapes,source_lines):
    """Find end-to-start joins, including near ends if strictly unambiguous."""
    result=[]
    byscrap={}
    for sh in shapes:
        if sh['nodes'] and sh['end'] is not None:
            byscrap.setdefault(sh['scrap_index'],[]).append(sh)
    for scrap_idx,items in byscrap.items():
        degree={}
        for sh in items:
            for node in (sh['nodes'][0],sh['nodes'][-1]):
                key=tuple(node['p']);degree[key]=degree.get(key,0)+1
        for a in items:
            if len(a['nodes'])<2 or a['close'] or a['nodes'][0]['p']==a['nodes'][-1]['p']:continue
            for b in items:
                if a is b or len(b['nodes'])<2 or b['close'] or b['nodes'][0]['p']==b['nodes'][-1]['p']:continue
                if a['type']!=b['type']:continue
                end=a['nodes'][-1]['p'];start=b['nodes'][0]['p'];gap=dist(end,start)
                if gap>NEAR:continue
                exact=(end==start)
                signatures=(options_signature(a,merging=True),options_signature(b,merging=True))
                attributes_match=signatures[0] is not None and signatures[0]==signatures[1]
                # Exact joins have degree two; near joins must not intersect other
                # endpoints within the tolerance and each must have one candidate.
                unique=starts_with_unique_endpoint(a,b,items,NEAR)
                next_body,_=merge_body_info(b,source_lines)
                safe=(attributes_match and clean_merge_body(a,source_lines)
                      and clean_merge_body(b,source_lines) and joining_attributes(a,b,source_lines)[1] is None and unique
                      and (not exact or degree.get(tuple(end),0)==2))
                blockers=merge_blockers(a,b,items,source_lines,NEAR)
                if exact and degree.get(tuple(end),0)!=2:
                    blockers.append(f"Společný bod má {degree.get(tuple(end),0)} evidovaných koncových bodů (očekávány 2)")
                if not safe and not blockers:
                    blockers.append('Podmínky bezpečného sloučení nejsou splněny; vyžaduje ruční kontrolu')
                reason=('Shodné atributy a směr; '+
                        ('přesná návaznost' if exact else f'korekce vzdálenosti {gap:.6g}')
                        if safe else 'Automatické sloučení blokováno: '+ ' | '.join(blockers))
                uid=hashlib.sha1(f'{path}:{a["start"]}:{b["start"]}:join'.encode()).hexdigest()[:16]
                result.append({'id':uid,'file':str(path.relative_to(ROOT)),'scrap':a['scrap'],
                    'type':a['type'],'line_id':a['id'] or b['id'],'start':a['start'],
                    'row':b['start'],'first_row':a['start'],'kind':'merge' if exact else 'near',
                    'x':round((end[0]+start[0])/2,4),'y':round((end[1]+start[1])/2,4),
                    'gap':round(gap,6),'safe':safe,'reason':reason,'blockers':blockers,
                    'ids':list(dict.fromkeys(z for z in (a['id'],b['id']) if z)),'shape_key':a['key'],'other_key':b['key'],
                    'close_setting':a['close_setting'],'endpoints_equal':exact,
                    'first_point':end,'last_point':start})
        # A near gap is allowed only when no second directed candidate competes
        # for either endpoint. A pair of exact and near matches is also ambiguous.
        for f in result:
            if f.get('shape_key') not in {q['key'] for q in items}:continue
            competitors=[q for q in result if q is not f and
                         (q['shape_key']==f['shape_key'] or q['other_key']==f['other_key'])]
            if competitors:
                f['safe']=False
                f.setdefault('blockers',[]).append('Kolize návrhů: stejná čára se účastní více návazností ('+', '.join(str(x['start'])+'→'+str(x['row']) for x in competitors[:5])+')')
                f['reason']='Automatické sloučení blokováno: '+' | '.join(f['blockers'])
    return result

def find_chains(path, findings, shapes):
    """Maximal directed chains, with exact and near eligible edges."""
    edges=[f for f in findings if f['kind'] in ('merge','near') and f['safe']]
    successors={}; predecessors={}
    for f in edges:
        successors.setdefault(f['shape_key'],[]).append(f)
        predecessors.setdefault(f['other_key'],[]).append(f)
    result=[];visited=set();bykey={sh['key']:sh for sh in shapes}
    for edge in edges:
        start=edge['shape_key']
        if start in predecessors or start in visited:continue
        nodes=[start];at=start;included=[]
        while len(successors.get(at,[]))==1:
            e=successors[at][0];nxt=e['other_key']
            if len(predecessors.get(nxt,[]))!=1 or nxt in nodes:break
            included.append(e);nodes.append(nxt);at=nxt
        visited.update(nodes)
        if len(nodes)<3:continue
        members=[bykey[k] for k in nodes]
        if len({(m['scrap_index'],options_signature(m,merging=True)) for m in members})!=1:continue
        uid=hashlib.sha1(f'{path}:chain:{": ".join(nodes)}'.encode()).hexdigest()[:16]
        result.append({'id':uid,'file':str(path.relative_to(ROOT)),
            'scrap':members[0]['scrap'],'type':members[0]['type'],'line_id':'',
            'start':members[0]['start'],'row':members[-1]['start'],
            'first_row':members[0]['start'],'kind':'chain',
            'x':included[0]['x'],'y':included[0]['y'],
            'gap':max(e['gap'] for e in included),'safe':True,
            'reason':f'Řetězec {len(nodes)} čar; řádky: '+', '.join(str(m['start']) for m in members)+
                     '; korekce konců: '+', '.join(str(e['gap']) for e in included),
            'shape_key':nodes[0], 'other_key':nodes[-1], 'chain_keys':nodes,
            'close_setting':members[0]['close_setting'],'endpoints_equal':all(e['kind']=='merge' for e in included),
            'first_point':members[0]['nodes'][-1]['p'],
            'last_point':members[-1]['nodes'][0]['p']})
    return result

def find_id_references(root, identifier):
    """Best-effort occurrences in .th/.th2 under root, excluding backup dirs.

    Does not resolve Therion scope, imports outside root, or preprocessor
    expansions. Never authorizes an ID-bearing line for automatic edits.
    """
    occurrences=[]
    for base,dirs,names in os.walk(root):
        dirs[:]=[d for d in dirs if d.casefold() not in SKIP]
        for filename in names:
            if Path(filename).suffix.lower() not in ('.th','.th2'):continue
            path=Path(base)/filename
            try:
                raw=path.read_bytes()
                try: content=raw.decode('utf-8-sig')
                except UnicodeDecodeError:content=raw.decode('cp1250')
            except (OSError,UnicodeError):continue
            for number,line in enumerate(content.splitlines(),1):
                code=line.split('#',1)[0].strip()
                if not code:continue
                tokens=code.split()
                if identifier not in tokens:continue
                if tokens[0]=='line' and '-id' in tokens and tokens.index('-id')+1<len(tokens) and tokens[tokens.index('-id')+1]==identifier:
                    continue
                if tokens[0]=='-id' and len(tokens)>1 and tokens[1]==identifier:continue
                occurrences.append({'file':str(path.relative_to(root)),'row':number,'context':code[:160],
                                    'command':tokens[0]})
    return occurrences


def annotate_id_references(found):
    """Index IDs in one filesystem traversal; no authority to modify any ID."""
    ids=set(f['line_id'] for f in found if f.get('line_id') and f['kind'] in ('merge','near'))
    refs={identifier:[] for identifier in ids}
    if not ids:return
    for base,dirs,names in os.walk(ROOT):
        dirs[:]=[d for d in dirs if d.casefold() not in SKIP]
        for filename in names:
            if Path(filename).suffix.lower() not in ('.th','.th2'):continue
            p=Path(base)/filename
            try:
                raw=p.read_bytes()
                try: content=raw.decode('utf-8-sig')
                except UnicodeDecodeError:content=raw.decode('cp1250')
            except (OSError,UnicodeError):continue
            for number,line in enumerate(content.splitlines(),1):
                code=line.split('#',1)[0].strip()
                if not code:continue
                tokens=code.split()
                found_ids=ids.intersection(tokens)
                if not found_ids:continue
                for identifier in found_ids:
                    if tokens[0]=='line' and '-id' in tokens and tokens.index('-id')+1<len(tokens) and tokens[tokens.index('-id')+1]==identifier:continue
                    if tokens[0]=='-id' and len(tokens)>1 and tokens[1]==identifier:continue
                    refs[identifier].append({'file':str(p.relative_to(ROOT)),'row':number,'context':code[:160],'command':tokens[0]})
    for f in found:
        if f['kind'] not in ('merge','near') or not f.get('ids'):continue
        details=[]
        for identifier in f['ids']:
            hits=refs.get(identifier,[])
            if hits:
                details.append('ID '+identifier+': '+str(len(hits))+' výskytů mimo deklaraci – '+
                               '; '.join(h['file']+':'+str(h['row'])+' ('+h['command']+')' for h in hits[:6]))
            else:
                details.append('ID '+identifier+': v prohledané složce nenalezen odkaz (neprokazuje nepoužití)')
        f.setdefault('blockers',[]).extend(details)
        f['reason']='Automatické sloučení blokováno: '+' | '.join(f['blockers'])


def scan():
    CACHE.clear();found=[];errors=[];files=0
    for base,dirs,names in os.walk(ROOT):
        dirs[:]=[d for d in dirs if d.casefold() not in SKIP]
        for name in sorted(names):
            if not name.lower().endswith('.th2'):continue
            p=Path(base)/name;files+=1
            try:
                obj=parse_file(p);CACHE[str(p.relative_to(ROOT))]=obj;found+=obj['findings']
            except Exception as exc:errors.append(f'{p.relative_to(ROOT)}: {exc}')
    annotate_id_references(found)
    return {'files':files,'findings':found,'errors':errors,'excluded_folders':sorted(SKIP)}

def preview(file,shape_key,x,y,scope,other_key=None,chain_keys=None):
    obj=CACHE[file];shapes=[s for s in obj['shapes'] if s['scrap']==next((q['scrap'] for q in obj['shapes'] if q['key']==shape_key),'')]
    if scope=='line':shapes=[s for s in shapes if s['key'] in (chain_keys or [shape_key,other_key])]
    out=[]
    for s in shapes:
        segs=[]
        for seg in s['segments']:
            pts=seg['points'];flat=flatten(tuple(pts),0.8) if seg['kind']=='bezier' else pts
            if scope not in ('all','line') and not any(abs(p[0]-x)<300 and abs(p[1]-y)<300 for p in flat):continue
            segs.append({'points':flat,'handles':pts if s['key']==shape_key and seg['kind']=='bezier' else None})
        if segs:out.append({'key':s['key'],'segments':segs,'selected':s['key']==shape_key,'other':s['key']==other_key or s['key'] in (chain_keys or [])[1:],'reverse_on': bool(re.search(r'(?:^|\s)-reverse\s+on(?:\s|$)', s['header'])),'type':s['type'], 'endpoints':[s['nodes'][0]['p'],s['nodes'][-1]['p']] if s['nodes'] else [],'chain_index':(chain_keys.index(s['key']) if chain_keys and s['key'] in chain_keys else -1)})
    return out

HTML=r'''<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Therion – kontrola TH2</title><style>
:root{font-family:system-ui,Segoe UI,sans-serif;color:#182536;background:#f4f6f9}*{box-sizing:border-box}body{margin:0;display:flex;flex-direction:column;height:100dvh}header{background:#17283d;color:white;padding:6px 16px;display:flex;align-items:center;gap:14px;flex-wrap:nowrap;flex:none;min-height:40px}header h2{margin:0;font-size:19px;line-height:1.25;white-space:nowrap}header small{color:#c8d4e3;font-size:12px}header .project-info{display:flex;align-items:center;gap:14px;flex:1;min-width:0;white-space:nowrap}header #root{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}header #excluded{flex:none;white-space:nowrap}header #excluded{opacity:.85}main{display:grid;grid-template-columns:minmax(280px,380px) 1fr;flex:1;min-height:0}aside{overflow:auto;border-right:1px solid #ccd4df;background:white;padding:12px}section{min-width:0;overflow:auto;padding:16px}button,select,input{font:inherit}button{border:1px solid #c2ccd8;background:white;border-radius:7px;padding:7px 11px;cursor:pointer}button:hover{background:#e8f0fa}button.primary{background:#1463a0;color:white;border-color:#1463a0}button.danger{background:#9b3535;color:white}button:disabled{opacity:.45;cursor:default}.entry{border:1px solid #d6dfe8;padding:10px;border-radius:9px;margin:8px 0;cursor:pointer}.entry.active{border:2px solid #1870b9;background:#edf6ff}.entry strong{display:block}.meta{font-size:12px;color:#617082;overflow-wrap:anywhere}.pill{display:inline-block;padding:2px 7px;background:#e7edf5;border-radius:6px;font-size:12px}.warn{color:#a32f2f}.good{color:#137a50}#canvas{width:100%;height:min(62vh,610px);border:1px solid #cad4df;background:white;border-radius:10px;touch-action:none;cursor:grab}.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0}.panel{background:white;border:1px solid #d7dfe9;border-radius:10px;padding:14px;margin-bottom:12px}.panel p{margin:6px 0}.spacer{flex:1}#status{white-space:pre-wrap;font-size:13px}.blockers{margin-top:8px;padding:9px 12px;background:#fff3f1;border-left:3px solid #c34c43;border-radius:5px;font-size:13px;line-height:1.5}.blockers strong{display:block;margin-bottom:3px}.blockers ul{margin:3px 0 0;padding-left:20px}.hidden{display:none}label{cursor:pointer}@media(max-width:950px){header{flex-wrap:wrap;gap:4px 12px}header .project-info{flex-basis:100%;flex-wrap:wrap;gap:3px 10px}header #root{flex-basis:100%}header #excluded{white-space:normal}}@media(max-width:760px){body{height:auto;min-height:100dvh}header{padding:8px 12px}header h2{font-size:18px}main{display:block;height:auto;min-height:0}aside{max-height:35vh}#canvas{height:45vh}}</style></head><body>
<header><h2>Therion · kontrola kresby · v20</h2><div class="project-info"><small id="root"></small><small id="excluded"></small></div></header><main><aside><div class="toolbar"><button onclick="rescan()">Znovu prohledat</button><span id="count"></span><small id="repairCount" class="meta"></small></div><input id="filter" placeholder="Hledat soubor, scrap, ID…" style="width:100%;padding:8px" oninput="renderList()"><div class="toolbar"><select id="kind" onchange="renderList()"><option value="">Všechny nálezy</option><option value="orientation">Orientace stěn</option><option value="reverse">Obrácení -reverse on</option><option value="dup">Duplicitní body</option><option value="loop">Smyčky</option><option value="open">Chybějící uzavření</option><option value="merge">Přesné návaznosti (dvojice)</option><option value="chain">Celé řetězce</option><option value="near">Blízké konce (spojení s korekcí)</option></select><select id="repairFilter" onchange="renderList()"><option value="">Všechny možnosti</option><option value="safe">Lze opravit</option><option value="review">Pouze kontrola</option></select><select id="decisionFilter" onchange="renderList()"><option value="">Všechna rozhodnutí</option><option value="fix">Ke změně</option><option value="later">Neprohlédnuté</option><option value="skip">Přeskočené</option></select></div><div id="list"></div></aside><section><div class="panel"><strong id="heading">Vyber nález vlevo</strong><div id="blockers" class="blockers hidden"></div><details id="seamPreview" class="hidden"><summary>Porovnat zápis stěny před a po obrácení</summary><pre id="seamBefore"></pre><pre id="seamAfter"></pre></details><p class="meta" id="detail"></p><div class="toolbar"><label><input type="checkbox" id="surround" checked onchange="draw()"> Okolní čáry</label><button onclick="zoom(0.6)">+ Přiblížit</button><button onclick="zoom(1.6)">− Oddálit</button><button onclick="resetView()">Vycentrovat</button><button onclick="fullScrap()">Celý scrap</button></div><svg id="canvas" viewBox="0 0 900 550" xmlns="http://www.w3.org/2000/svg"></svg><p class="meta">Orientace stěny: žlutá šipka ukazuje současnou volnou stranu, zelená navrženou, šedá aktuální volnou stranu okolních stěn. · Červená: původní čára · zelená přerušovaná: návrh opravy Bézierovy smyčky nebo návaznosti blízkých konců · tyrkysová přerušovaná: navržené uzavření · šedá: okolí · oranžová: táhla Bézierových křivek · červený kroužek: nález. Posouvání tažením myši, zoom kolečkem.</p><div class="toolbar"><button onclick="choose('skip')">Přeskočit</button><button onclick="choose('later')">Později</button><button id="fix" class="primary" onclick="choose('fix')">Schválit odstranění bodu</button><span id="decision"></span></div></div><div class="panel"><strong>Hromadné opravy</strong><p class="meta">Blízké konce: při spojení se začátek navazující čáry přesune na přesný konec předchozí; řídicí body Bézierů zůstávají stejné. Zkontroluj zelený náhled. Uzavření je povoleno jen při přesné shodě prvního a posledního bodu. Zkontroluj náhled před schválením. U sousedních shodných bodů lze odstranit i celý Bézierův segment tvořící smyčku. Její tvar se tím změní; schvaluj jednotlivě.</p><div class="toolbar"><button onclick="exportCsv()">Export CSV</button><button onclick="showPlan()">Zobrazit plán změn</button><button class="danger" onclick="apply()">Zálohovat a provést schválené změny</button></div><div id="status"></div></div></section></main>
<script>
let data=[], decisions={}, selected=null, shapes=[], view=null, full=false, dragging=null, overview=null, previewRequest=0, decisionKey="", pendingDecisions=new Set();
const $=id=>document.getElementById(id), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,body){let r=await fetch(path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});let v=await r.json();if(!r.ok)throw Error(v.error||r.status);return v}
async function init(){let r=await api('/api/scan');data=r.findings;$('root').textContent=r.root+' · '+r.files+' souborů';$('root').title=$('root').textContent;$('excluded').textContent='Vyloučeno: '+r.excluded_folders.join(' · ');$('excluded').title=$('excluded').textContent;$('root').title=r.root+' · '+r.files+' souborů';$('excluded').title='Vyloučené složky včetně podadresářů: '+r.excluded_folders.join(' · ');$('count').textContent=data.length+' nálezů';$('repairCount').textContent=data.filter(f=>f.safe).length+' opravitelných / '+data.filter(f=>!f.safe).length+' ke kontrole';decisionKey='therion_decisions_'+r.root;try{decisions=JSON.parse(localStorage.getItem(decisionKey)||'{}')}catch(e){decisions={}}for(let id of r.skipped)decisions[id]='skip';for(let f of data){if(!f.safe&&decisions[f.id]==='fix')delete decisions[f.id]}renderList();if(data.length)selectItem(data[0].id);if(r.errors.length)$('status').textContent=r.errors.join('\n')}
function save(){localStorage.setItem(decisionKey,JSON.stringify(decisions))}
function affected(f){return f.kind==='chain'?f.chain_keys:((f.kind==='merge'||f.kind==='near')?[f.shape_key,f.other_key]:[f.shape_key])}
function conflicts(f){if(!f.safe)return [];let mine=affected(f);return data.filter(o=>o.id!==f.id&&decisions[o.id]==='fix'&&(['merge','near','chain','reverse'].includes(f.kind)||['merge','near','chain','reverse'].includes(o.kind))&&affected(o).some(k=>mine.includes(k))).map(o=>o)}
function conflictLabel(f){let c=conflicts(f);return c.length?'Konflikt se schváleným návrhem: '+c.map(o=>o.kind==='chain'?'řetězec '+o.start:o.kind+' ř. '+o.start).join(', '):''}
function visibleFindings(){let q=$('filter').value.toLowerCase(),k=$('kind').value,d=$('decisionFilter').value,repair=$('repairFilter').value;return data.filter(f=>(!k||(f.orientation?"orientation":f.kind)===k)&&(!repair||(repair==='safe'?f.safe:!f.safe))&&(!d||(decisions[f.id]||'later')===d)&&(!q||[f.file,f.scrap,f.line_id,f.type,f.row].join(' ').toLowerCase().includes(q)))}
function renderList(){$('list').innerHTML=visibleFindings().map(f=>`<div class="entry ${selected===f.id?'active':''}" onclick="selectItem('${f.id}')"><strong>${f.orientation?'Orientace stěny':f.kind==='reverse'?'Obrátit směr čáry':f.kind==='dup'?'Duplicitní bod':f.kind==='open'?'Chybí uzavření':f.kind==='merge'?'Sloučení čar':f.kind==='chain'?'Sloučení řetězce':f.kind==='near'?'Blízké konce':'Smyčka'} <span class="pill">${esc(decisions[f.id]||'později')}</span></strong><div class="meta">${esc(f.file)}<br>${esc(f.scrap)} · ${esc(f.type)} ${esc(f.line_id)} · ř. ${f.row}${f.first_row?' / '+f.first_row:''}</div><small class="${f.safe&&!conflicts(f).length?'good':'warn'}">${f.kind==='reverse'?(f.safe?'Lze obrátit':'Pouze kontrola'):f.kind==='open'?'Možnost uzavřít':f.kind==='near'?'Odchylka '+f.gap+(f.safe?' (lze schválit)':' (jen kontrola)'):f.kind==='chain'?'Řetězec '+f.chain_keys.length+' čar':f.kind==='merge'?(f.safe?'Lze schválit sloučení':'Pouze kontrola sloučení'):f.safe?'Lze schválit':'Pouze kontrola'}${conflictLabel(f)?'<br>'+esc(conflictLabel(f)):''}</small></div>`).join('')||'<p>Žádné nálezy.</p>'}
function renderSeamPreview(f) {
    $('seamPreview').classList.toggle('hidden', !f.seam_preview);
    $('seamPreview').open = false;
    $('seamBefore').textContent = f.seam_preview ? 'Původní zápis\n' + f.seam_preview.before : '';
    $('seamAfter').textContent = f.seam_preview ? 'Po obrácení\n' + f.seam_preview.after : '';
}
async function selectItem(id){selected=id;let f=data.find(x=>x.id===id);if(!f)return;full=false;renderSeamPreview(f);$('heading').textContent=(f.orientation?'Orientace stěny':f.kind==='reverse'?'Obrátit směr čáry':f.kind==='dup'?'Duplicitní bod':f.kind==='open'?'Chybí uzavření':f.kind==='merge'?'Přesná návaznost':f.kind==='chain'?'Celý řetězec':f.kind==='near'?'Blízké konce':'Bézierova smyčka')+' · '+f.type+' '+(f.line_id||'bez ID');$('detail').textContent=(f.kind==='chain'?'Řetězec '+f.chain_keys.length+' čar · ':'')+f.file+' · scrap '+f.scrap+' · line řádek '+f.start+' · nález řádek '+f.row+(f.first_row?' / '+f.first_row:'')+' · XY '+f.x+', '+f.y+' · -close '+f.close_setting+' · '+(f.reason||'')+' · koncové body '+(f.endpoints_equal?'shodné':'rozdílné')+(f.gap!==undefined?' · odchylka '+f.gap:'');let blockers=(f.blockers||[]);let box=$('blockers');if((f.kind==='merge'||f.kind==='near')&&!f.safe){box.classList.remove('hidden');box.innerHTML='<strong>Proč nelze sloučit automaticky:</strong><ul>'+blockers.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>'}else{box.classList.add('hidden');box.innerHTML=''};$('fix').disabled=!f.safe||conflicts(f).length>0;$('fix').textContent=f.orientation?'Schválit přepočet směru stěny':f.kind==='reverse'?'Schválit obrácení čáry (-reverse on → bez reverse)':f.kind==='open'?'Schválit uzavření (-close on)':(f.kind==='merge'||f.kind==='near')?'Schválit spojení čar':f.kind==='chain'?'Schválit celý řetězec ('+f.chain_keys.length+' čar)':f.kind==='loop'?'Schválit navrženou opravu smyčky':'Schválit odstranění bodu / smyčky';$('decision').textContent='Rozhodnutí: '+(decisions[id]||'později')+(conflictLabel(f)?' · '+conflictLabel(f):'');view=null;overview=null;await draw();renderList()}
function buildOverview(scrapShapes) {
    const segments = scrapShapes.flatMap(shape => shape.segments);
    if (!segments.length) return null;
    let left = Infinity, bottom = Infinity, right = -Infinity, top = -Infinity;
    for (const {points} of segments) {
        for (const [x, y] of points) {
            left = Math.min(left, x); right = Math.max(right, x);
            bottom = Math.min(bottom, y); top = Math.max(top, y);
        }
    }
    const scale = Math.min(196 / Math.max(1, right - left), 100 / Math.max(1, top - bottom));
    const xAt = x => 106 + (x - (left + right) / 2) * scale;
    const yAt = y => 76 - (y - (bottom + top) / 2) * scale;
    const lines = segments.map(({points}) =>
        '<polyline points="' + points.map(([x, y]) => xAt(x).toFixed(2) + ',' + yAt(y).toFixed(2)).join(' ') + '"/>'
    ).join('');
    return {xAt, yAt, lines};
}
function renderOverview(f) {
    if (!overview) return '';
    const {xAt, yAt, lines} = overview;
    const left = Math.max(4, xAt(view.x)), right = Math.min(208, xAt(view.x + view.w));
    const top = Math.max(24, yAt(view.y + view.h)), bottom = Math.min(128, yAt(view.y));
    const frame = right > left && bottom > top
        ? '<rect x="' + left + '" y="' + top + '" width="' + (right-left) + '" height="' + (bottom-top) + '" fill="#1870b9" fill-opacity=".09" stroke="#1870b9" stroke-width="1.5"/>'
        : '';
    return '<g transform="translate(676 12)" pointer-events="none">' +
        '<rect width="212" height="132" rx="8" fill="white" fill-opacity=".96" stroke="#cad4df"/>' +
        '<text x="9" y="16" font-size="12" fill="#182536">Celý scrap</text>' +
        '<g fill="none" stroke="#617082" stroke-width="1.1">' + lines + '</g>' + frame +
        '<circle cx="' + xAt(f.x) + '" cy="' + yAt(f.y) + '" r="3" fill="#d63135"/>' +
        '</g>';
}
async function draw() {
    const f = data.find(item => item.id === selected);
    if (!f) return;
    const request = ++previewRequest;
    const scope = full ? 'all' : f.kind === 'chain' ? 'line' : $('surround').checked ? 'near' : 'line';
    const preview = api('/api/preview', {id: f.id, scope});
    const wholeScrap = overview ? null : scope === 'all' ? preview :
        api('/api/preview', {id: f.id, scope: 'all'}).catch(() => null);
    const [previewShapes, scrapShapes] = await Promise.all([preview, wholeScrap]);
    if (request !== previewRequest) return;
    shapes = previewShapes;
    if (scrapShapes) overview = buildOverview(scrapShapes);
    if (!view && (full || f.kind === 'chain')) {
        const points = shapes.flatMap(shape => shape.segments.flatMap(segment => segment.points));
        if (points.length) {
            const xs = points.map(point => point[0]), ys = points.map(point => point[1]);
            const x = Math.min(...xs), y = Math.min(...ys);
            const w = Math.max(30, Math.max(...xs) - x), h = Math.max(20, Math.max(...ys) - y);
            const padding = full ? .08 : .15;
            view = {x: x-w*padding, y: y-h*padding, w: w*(1+2*padding), h: h*(1+2*padding)};
        }
    }
    if (!view) resetView();
    else renderSvg();
}
function fullScrap() {
    full = true;
    view = null;
    return draw();
}
function resetView(){let f=data.find(x=>x.id===selected);if(!f)return;view={x:f.x-160,y:f.y-98,w:320,h:196};renderSvg()}
function renderSvg(){if(!view)return;let f=data.find(x=>x.id===selected);let svg=$('canvas');let {x,y,w,h}=view;let aspect=900/550;if(w/h>aspect){let nh=w/aspect;y-=(nh-h)/2;h=nh}else{let nw=h*aspect;x-=(nw-w)/2;w=nw}view={x,y,w,h};let xx=p=>(900*(p[0]-x)/w).toFixed(2),yy=p=>(550-550*(p[1]-y)/h).toFixed(2);let out='';for(let s of shapes){for(let seg of s.segments){let p=seg.points;if(p.length<2)continue;out+=`<polyline points="${p.map(q=>xx(q)+','+yy(q)).join(' ')}" fill="none" stroke="${f.kind==='chain'&&s.chain_index>=0?['#d63135','#1485c5','#16a085','#c08427','#8b5cf6'][s.chain_index%5]:s.selected?'#d63135':s.other?'#1485c5':'#a8b0b9'}" stroke-width="${s.selected||s.other?3:1.4}" stroke-linejoin="round"/>`;if(s.selected&&seg.handles){let c=seg.handles;for(let pair of [[c[0],c[1]],[c[2],c[3]]])out+=`<line x1="${xx(pair[0])}" y1="${yy(pair[0])}" x2="${xx(pair[1])}" y2="${yy(pair[1])}" stroke="#dc9b32" stroke-width="1" stroke-dasharray="4 3"/>`;for(let q of [c[1],c[2]])out+=`<circle cx="${xx(q)}" cy="${yy(q)}" r="3" fill="#dc9b32"/>`}}}if(f.kind==='loop' && f.proposed_points){let p=f.proposed_points;let ps=[];for(let j=0;j<=80;j++){let t=j/80,u=1-t;ps.push([u*u*u*p[0][0]+3*u*u*t*p[1][0]+3*u*t*t*p[2][0]+t*t*t*p[3][0],u*u*u*p[0][1]+3*u*u*t*p[1][1]+3*u*t*t*p[2][1]+t*t*t*p[3][1]])}out+=`<polyline points="${ps.map(q=>xx(q)+','+yy(q)).join(' ')}" fill="none" stroke="#0e9b65" stroke-width="3.5" stroke-dasharray="7 3"/>`;}if(f.kind==='near'){
let a=f.first_point,b=f.last_point;
out+=`<line x1="${xx(a)}" y1="${yy(a)}" x2="${xx(b)}" y2="${yy(b)}" stroke="#e7a02d" stroke-width="3" stroke-dasharray="4 3"/>`;
let next=shapes.find(z=>z.key===f.other_key);
if(next&&next.segments.length){let seg=next.segments[0],ps=seg.points;
if(seg.handles&&seg.handles.length===4){let q=seg.handles,curve=[];
for(let j=0;j<=70;j++){let t=j/70,u=1-t;
curve.push([u*u*u*a[0]+3*u*u*t*q[1][0]+3*u*t*t*q[2][0]+t*t*t*q[3][0],u*u*u*a[1]+3*u*u*t*q[1][1]+3*u*t*t*q[2][1]+t*t*t*q[3][1]])}
out+=`<polyline points="${curve.map(q=>xx(q)+','+yy(q)).join(' ')}" fill="none" stroke="#0e9b65" stroke-width="3" stroke-dasharray="7 3"/>`;
}else if(ps.length>=2){out+=`<line x1="${xx(a)}" y1="${yy(a)}" x2="${xx(ps[ps.length-1])}" y2="${yy(ps[ps.length-1])}" stroke="#0e9b65" stroke-width="3" stroke-dasharray="7 3"/>`}
}}
if(f.orientation){
for (const wall of shapes) {
    if (wall.selected || wall.type !== 'wall') continue;
    let arrow = '', bestLength = 0;
    for (const {points} of wall.segments) {
        if (points.length < 2) continue;
        const i = Math.floor((points.length - 1) / 2);
        const [ax, ay] = [+xx(points[i]), +yy(points[i])];
        const [bx, by] = [+xx(points[i+1]), +yy(points[i+1])];
        const x = (ax+bx)/2, y = (ay+by)/2;
        const length = Math.hypot(bx-ax, by-ay);
        if (length <= bestLength || x < 0 || x > 900 || y < 0 || y > 550) continue;
        bestLength = length;
        const sign = wall.reverse_on ? -1 : 1;
        const dx = sign*(by-ay)/length, dy = -sign*(bx-ax)/length;
        const tx = x+13*dx, ty = y+13*dy;
        arrow = '<path d="M'+x+','+y+' L'+tx+','+ty+' M'+
            (tx-4*dx-3*dy)+','+(ty-4*dy+3*dx)+' L'+tx+','+ty+' L'+
            (tx-4*dx+3*dy)+','+(ty-4*dy-3*dx)+
            '" fill="none" stroke="#73808d" stroke-width="1.6"/>';
    }
    out += arrow;
}
let sh=shapes.find(q=>q.selected);
for(let seg of (sh?.segments||[])){
 let p=seg.points;
 let i=Math.floor((p.length-1)/2);
 let [ax,ay]=[+xx(p[i]),+yy(p[i])], [bx,by]=[+xx(p[i+1]),+yy(p[i+1])];
 let len=Math.hypot(bx-ax,by-ay);if(len<.1)continue;
 let x=(ax+bx)/2,y=(ay+by)/2, sign=f.reverse_on?-1:1;
 let nx=sign*(by-ay)/len,ny=-sign*(bx-ax)/len;
 for(let [direction,color] of [[1,'#e7a02d'],[-1,'#0e9b65']]){
  let dx=direction*nx,dy=direction*ny, tx=x+18*dx,ty=y+18*dy;
  out+=`<path d="M${x},${y} L${tx},${ty} M${tx-6*dx-4*dy},${ty-6*dy+4*dx} L${tx},${ty} L${tx-6*dx+4*dy},${ty-6*dy-4*dx}" fill="none" stroke="${color}" stroke-width="2.5"/>`;
 }
}
}
if(f.kind==='open'){let sh=shapes.find(q=>q.selected);if(sh&&sh.endpoints.length===2){let a=sh.endpoints[0],b=sh.endpoints[1];out+=`<line x1="${xx(a)}" y1="${yy(a)}" x2="${xx(b)}" y2="${yy(b)}" stroke="#0d9488" stroke-width="3" stroke-dasharray="8 5"/>`}}out+=`<circle cx="${xx([f.x,f.y])}" cy="${yy([f.x,f.y])}" r="10" fill="none" stroke="#d63135" stroke-width="2.5"/><circle cx="${xx([f.x,f.y])}" cy="${yy([f.x,f.y])}" r="2.5" fill="#d63135"/>`;svg.innerHTML=out+renderOverview(f)}
function zoom(f){if(!view)return;let cx=view.x+view.w/2,cy=view.y+view.h/2;view={x:cx-view.w*f/2,y:cy-view.h*f/2,w:view.w*f,h:view.h*f};renderSvg()}
$('canvas').addEventListener('wheel',e=>{e.preventDefault();zoom(e.deltaY<0?.8:1.25)},{passive:false});$('canvas').addEventListener('pointerdown',e=>{dragging={x:e.clientX,y:e.clientY,v:{...view}};$('canvas').setPointerCapture(e.pointerId)});$('canvas').addEventListener('pointermove',e=>{if(!dragging)return;let r=$('canvas').getBoundingClientRect();view={...dragging.v,x:dragging.v.x-(e.clientX-dragging.x)*dragging.v.w/r.width,y:dragging.v.y+(e.clientY-dragging.y)*dragging.v.h/r.height};renderSvg()});$('canvas').addEventListener('pointerup',()=>dragging=null);
async function choose(v){const id=selected;if(!id||pendingDecisions.has(id))return;let f=data.find(x=>x.id===id);if(v==='fix'&&(!f.safe||conflicts(f).length)){ $('status').textContent=conflictLabel(f)||'Oprava není povolena';return;}const visible = v === 'fix' ? visibleFindings() : [];
const index = visible.findIndex(item => item.id === selected);
const next = index >= 0 ? visible[index + 1] : undefined;
if (v === 'skip' || decisions[id] === 'skip') {
    pendingDecisions.add(id);
    try {
        await api('/api/skip', {id, skipped: v === 'skip'});
    } catch (error) {
        $('status').textContent = 'Rozhodnutí se nepodařilo uložit: ' + error.message;
        return;
    } finally {
        pendingDecisions.delete(id);
    }
}
decisions[id]=v;save();if(selected===id)$('decision').textContent=v;renderList();if (next && selected===id) {
    return selectItem(next.id).then(() => {
        $('list').querySelector('.entry.active')?.scrollIntoView({block: 'nearest'});
    }).catch(error => $('status').textContent = error.message);
}}
function selectedFixes(){return data.filter(f=>f.safe&&decisions[f.id]==='fix').map(f=>f.id)}
function showPlan(){let a=data.filter(f=>selectedFixes().includes(f.id));$('status').textContent=a.length?`Připraveno ${a.length} schválených změn v ${new Set(a.map(f=>f.file)).size} souborech:\n`+a.map(f=>f.file+' · ř. '+f.row).join('\n'):'Žádné schválené bezpečné opravy.'}
async function apply(){let ids=selectedFixes();if(!ids.length){$('status').textContent='Žádné schválené bezpečné opravy.';return}if(!confirm(`Zálohovat a změnit ${ids.length} nálezů? Změny se provedou přímo v původních souborech.`))return;try{let r=await api('/api/apply',{ids});$('status').textContent=JSON.stringify(r,null,2);decisions={};save();await init()}catch(e){$('status').textContent='CHYBA: '+e.message}}
function exportCsv(){let h=['soubor','scrap','typ','id','radek','prvni_radek','problem','close','shodne_konce','odchylka','druha_cara','x','y','rozhodnuti'];let rows=data.map(f=>[f.file,f.scrap,f.type,f.line_id,f.row,f.first_row||'',f.kind,f.close_setting,f.endpoints_equal,f.gap??'',f.other_key??'',f.x,f.y,decisions[f.id]||'later']);let csv=[h,...rows].map(r=>r.map(v=>'"'+String(v).replaceAll('"','""')+'"').join(';')).join('\r\n');let a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'}));a.download='therion_nalezy.csv';a.click();URL.revokeObjectURL(a.href)}
async function rescan(){if(!confirm('Znovu načíst soubory? Rozhodnutí zůstanou uložená, ale změněné nálezy mohou mít nové identifikátory.'))return;await init()}
init().catch(e=>$('status').textContent=e.message);
</script></body></html>'''

SKIP_LOCK = threading.Lock()

def skipped_findings(finding_id=None, skipped=False):
    profile = Path(os.environ.get('LOCALAPPDATA') or Path.home())
    project_key = hashlib.sha256(os.fsencode(os.path.normcase(str(ROOT)))).hexdigest()
    path = profile / 'TherionTH2Inspector' / (project_key + '.json')
    with SKIP_LOCK:
        try:
            choices = set(json.loads(path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            choices = set()
        if finding_id is not None:
            if skipped:
                choices.add(finding_id)
            else:
                choices.discard(finding_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            draft = path.with_suffix('.tmp')
            draft.write_text(json.dumps(sorted(choices)), encoding='utf-8')
            draft.replace(path)
        return sorted(choices)

class Handler(BaseHTTPRequestHandler):
    def respond(self,code,obj):
        b=json.dumps(obj,ensure_ascii=False).encode('utf-8');self.send_response(code);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
    def do_GET(self):
        if urlparse(self.path).path=='/':
            b=HTML.encode();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
        elif self.path=='/api/scan':
            r=scan();r['root']=str(ROOT);r['skipped']=skipped_findings();self.respond(200,r)
        else:self.respond(404,{'error':'Nenalezeno'})
    def do_POST(self):
        try:
            size=int(self.headers.get('Content-Length',0));assert 0<size<2000000
            req=json.loads(self.rfile.read(size));route=urlparse(self.path).path
            if route=='/api/preview':
                f=next((f for o in CACHE.values() for f in o['findings'] if f['id']==req['id']),None)
                if not f:raise ValueError('Nález nebyl nalezen')
                self.respond(200,preview(f['file'],f['shape_key'],f['x'],f['y'],req.get('scope','near'),f.get('other_key'),f.get('chain_keys')))
            elif route=='/api/skip':
                finding_id = req['id']
                if not any(f['id'] == finding_id for obj in CACHE.values() for f in obj['findings']):
                    raise ValueError('Nález nebyl nalezen')
                self.respond(200, skipped_findings(finding_id, req['skipped'] is True))
            elif route=='/api/apply':self.respond(200,apply_fixes(req['ids']))
            else:self.respond(404,{'error':'Neznámý požadavek'})
        except Exception as e:self.respond(400,{'error':str(e)})
    def log_message(self,*args):pass

def apply_fixes(ids):
    if not isinstance(ids,list) or not ids:raise ValueError('Žádné vybrané opravy')
    byid={f['id']:f for obj in CACHE.values() for f in obj['findings']}
    chosen=[]
    for id in set(ids):
        f=byid.get(id)
        if f is None or f['kind'] not in ('dup','open','merge','near','chain','loop','reverse') or not f['safe']:raise ValueError('Nález není povoleno automaticky opravit: '+str(id))
        chosen.append(f)
    # A line may participate in exactly one selected merge operation.
    merged_keys=[key for f in chosen if f['kind'] in ('merge','near','chain')
                 for key in (f['chain_keys'] if f['kind']=='chain' else (f['shape_key'],f['other_key']))]
    if len(merged_keys)!=len(set(merged_keys)):
        raise ValueError('Konfliktní slučování: jedna čára patří do více schválených návrhů')
    if any(f['shape_key'] in merged_keys for f in chosen if f['kind'] not in ('merge','near','chain')):
        raise ValueError('Sloučení a další opravy téže čáry proveď v oddělených dávkách')
    if len({f['shape_key'] for f in chosen if f['kind']=='reverse'}) != sum(f['kind']=='reverse' for f in chosen):
        raise ValueError('Vícenásobné obrácení jedné čáry')
    if any(f['shape_key'] in {r['shape_key'] for r in chosen if r['kind']=='reverse'} for f in chosen if f['kind']!='reverse'):
        raise ValueError('Obrácení a další opravu téže čáry proveď odděleně')
    segment_targets=[(f['shape_key'],f['row']) for f in chosen if f['kind'] in ('dup','loop')]
    if len(segment_targets)!=len(set(segment_targets)):
        raise ValueError('Konfliktní opravy stejného segmentu')
    grouped={}
    for f in chosen:grouped.setdefault(f['file'],[]).append(f)
    changes=[]
    # Validate all sources before writing any file.
    for rel,fs in grouped.items():
        path=(ROOT/rel).resolve()
        if not path.is_relative_to(ROOT.resolve()):raise ValueError('Cesta mimo projekt')
        original=path.read_bytes();obj=CACHE[rel]
        if hashlib.sha256(original).hexdigest()!=obj['hash']:raise ValueError('Soubor se mezitím změnil, spusť novou kontrolu: '+rel)
        lines=obj['lines'][:]
        # All source ranges refer to the untouched parse; perform atomic group edits.
        occupied=set()
        for f in fs:
            if f['kind'] not in ('merge','near','chain'):continue
            keys=f['chain_keys'] if f['kind']=='chain' else [f['shape_key'],f['other_key']]
            members=[next(sh for sh in obj['shapes'] if sh['key']==k) for k in keys]
            if len(members)<2 or len(set(keys))!=len(keys):raise ValueError('Neplatný řetězec')
            reference=members[0]
            for i,sh in enumerate(members):
                rows=set(range(sh['start'],sh['end']+1))
                if rows & occupied:raise ValueError('Překryv slučovaných bloků')
                occupied |= rows
                if options_signature(sh,merging=True)!=options_signature(reference,merging=True) or sh['id'] or options_signature(sh) is None:
                    raise ValueError('Nekompatibilní atributy')
                if sh['scrap_index']!=reference['scrap_index']:
                    raise ValueError('Čáry z různých scrapů')
                if i and dist(members[i-1]['nodes'][-1]['p'],sh['nodes'][0]['p'])>NEAR:
                    raise ValueError('Návaznost už není platná')
            joined=[obj['lines'][reference['start']-1]]
            for index,sh in enumerate(members):
                info,error=merge_body_info(sh,obj['lines'])
                if info is None:raise ValueError('Nekompatibilní obsah line: '+str(error))
                if index:
                    extra,error=joining_attributes(members[index-1],sh,obj['lines'])
                    if error:raise ValueError('Nepřenositelné atributy napojovacího bodu: '+error)
                    joined.extend(extra)
                groups=info['groups']
                first_anchor=1 if index else 0
                for anchor,group in enumerate(groups[first_anchor:],start=first_anchor):
                    joined.append(group['coord'])
                    # The last anchor of an intermediate line owns no outgoing segment.
                    junction=anchor==len(groups)-1 and index<len(members)-1
                    joined.extend(raw for key,raw,val in group['attrs'] if not (junction and key=='subtype'))
            newline='\r\n' if obj['lines'][reference['start']-1].endswith('\r\n') else '\n'
            joined+=['endline'+newline]
            lines[reference['start']-1]=''.join(joined)
            for sh in members:
                for row in range(sh['start'],sh['end']+1):
                    if row!=reference['start']:lines[row-1]=''
        for f in fs:
            if f['kind'] in ('merge','near','chain'):continue
            if f['kind']=='reverse':
                sh=next(sh for sh in obj['shapes'] if sh['key']==f['shape_key'])
                orientation=f.get('orientation',False)
                body=reverse_body(sh,obj['lines'],orientation=orientation)
                header=obj['lines'][sh['start']-1] if orientation else reversed_header(sh,obj['lines'])
                lines[sh['start']-1]=header+''.join(body)+'endline'+('\r\n' if obj['lines'][sh['end']-1].endswith('\r\n') else '\n')
                for row in range(sh['start']+1,sh['end']+1):lines[row-1]=''
                continue
            if f['kind']=='open':
                row=f['start']
                # Existing -close option can appear on a separate line inside the line block.
                nextline=next((i for i in range(row, len(lines)) if lines[i].split('#',1)[0].strip()=='endline'),None)
                if nextline is None:raise ValueError('Chybí endline: '+rel+':'+str(row))
                optrow=next((i for i in range(row,nextline) if re.match(r'^\s*-close\s+(?:on|off|auto)\s*(?:#.*)?$',lines[i].strip())),None)
                if optrow is not None:
                    lines[optrow]=re.sub(r'(-close\s+)(?:on|off|auto)',r'\1on',lines[optrow],count=1)
                    continue
                header=lines[row-1];base,sep,comment=header.partition('#')
                if re.search(r'(?<!\S)-close\s+(?:on|off|auto)(?!\S)',base):
                    base=re.sub(r'(?<!\S)-close\s+(?:on|off|auto)(?!\S)','-close on',base,count=1)
                else:base=base.rstrip('\r\n').rstrip()+' -close on'+('\r\n' if header.endswith('\r\n') else '\n' if header.endswith('\n') else '')
                lines[row-1]=base+('#'+comment if sep else '')
                continue
            if f['kind']=='loop':
                row=f['row'];old=lines[row-1];parts=old.split('#',1)[0].split()
                proposal=f.get('proposed_points')
                if len(parts)!=6 or not proposal:raise ValueError('Nelze upravit Bézierův segment: '+rel+':'+str(row))
                # Protect the endpoint and only change control handles.
                if [float(z) for z in parts[-2:]]!=proposal[3]:
                    raise ValueError('Neshoda koncového bodu')
                indent=re.match(r'^\s*',old).group(0)
                comment='#'+old.partition('#')[2].rstrip('\r\n') if '#' in old else ''
                newline='\r\n' if old.endswith('\r\n') else '\n' if old.endswith('\n') else ''
                coords=[*proposal[1],*proposal[2]]
                fmt=lambda v: ('%.6f'%v).rstrip('0').rstrip('.')
                lines[row-1]=indent+' '.join([*(fmt(z) for z in coords),*parts[-2:]])+(' '+comment if comment else '')+newline
                continue
            row=f['row'];txt=lines[row-1].split('#',1)[0].strip().split()
            if len(txt) not in (2,6) or not all(re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?',v) for v in txt):raise ValueError('Řádek není jednoduchý bod: '+rel+':'+str(row))
            lines[row-1]=''
        new=''.join(lines).encode(obj['encoding'])
        changes.append((path,rel,original,new,fs))
    therion_root=Path(r'C:\Therion').resolve()
    project=ROOT.resolve()
    backup_base=(therion_root/'Zálohy'/project.relative_to(therion_root)
                 if project.is_relative_to(therion_root) else ROOT/'_Therion_zalohy')
    folder=backup_base/datetime.now().strftime('%Y-%m-%d_%H-%M-%S_%f')
    folder.mkdir(parents=True,exist_ok=False)
    for path,rel,original,new,fs in changes:
        dest=folder/rel;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(original)
    log={'created':datetime.now().isoformat(),'root':str(ROOT),'changes':[{'file':rel,'rows_removed':[f['row'] for f in fs if f['kind']=='dup'],'lines_closed':[f['start'] for f in fs if f['kind']=='open'],'merged_lines':[[f['start'],f['row']] for f in fs if f['kind'] in ('merge','near')],'merged_chains':[[k for k in f['chain_keys']] for f in fs if f['kind']=='chain'],'curves_adjusted':[f['row'] for f in fs if f['kind']=='loop']} for _,rel,_,_,fs in changes]}
    (folder/'protokol.json').write_text(json.dumps(log,ensure_ascii=False,indent=2),encoding='utf-8')
    written=[]
    try:
        for path,rel,original,new,fs in changes:
            temp=path.with_name(path.name+'.therion_tmp');temp.write_bytes(new);os.replace(temp,path);written.append((path,original))
    except Exception:
        for path,original in written:path.write_bytes(original)
        raise
    return {'upraveno_souboru':len(changes),'odstraneno_bodu_a_smycek':sum(f['kind']=='dup' for f in chosen),'uzavreno_car':sum(f['kind']=='open' for f in chosen),'slouceno_dvojic':sum(f['kind']=='merge' for f in chosen),'slouceno_retezcu':sum(f['kind']=='chain' for f in chosen),'opraveno_krivkovych_smycek':sum(f['kind']=='loop' for f in chosen),'zaloha':str(folder),'protokol':str(folder/'protokol.json')}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('folder',nargs='?',default='.');p.add_argument('--port',type=int,default=0);p.add_argument('--tolerance',type=float,default=.15);p.add_argument('--near',type=float,default=1.0);args=p.parse_args()
    ROOT=Path(args.folder).expanduser().resolve();TOL=args.tolerance;NEAR=max(0,args.near)
    if not ROOT.is_dir():p.error('Zadaný adresář neexistuje')
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    url=f'http://127.0.0.1:{server.server_port}/';print('Therion kontrola:',url,flush=True);print('Ukončení: Ctrl+C',flush=True)
    threading.Timer(.6,lambda:webbrowser.open(url)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
