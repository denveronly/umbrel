"""Authenticated playlist access via YouTube Data API v3."""
import json
import requests
from pathlib import Path
from ytmusicapi import OAuthCredentials
from ytmusicapi.auth.oauth.token import RefreshingToken

OK = 'STATUS_SUCCEEDED'

class LibraryError(Exception):
    pass

def images(snippet):
    thumbs = snippet.get('thumbnails', {})
    return [thumbs[k] for k in ('default','medium','high') if k in thumbs]

class Library:
    def __init__(self, client, token):
        key, secret = json.loads(client.read_text())
        self.auth = RefreshingToken(credentials=OAuthCredentials(key,secret),
                                    **json.loads(Path(token).read_text()))
        self.path = Path(token)

    def call(self, resource, method='GET', body=None, **params):
        try:
            if self.auth.is_expiring:
                self.auth.update(self.auth.credentials.refresh_token(self.auth.refresh_token))
                self.auth.store_token(self.path)
            access = self.auth.access_token
        except requests.RequestException:
            raise
        except Exception:
            raise LibraryError('Не удалось обновить доступ. Подключите Google заново в разделе «Аккаунт».') from None
        r = requests.request(method, 'https://www.googleapis.com/youtube/v3/'+resource,
                             headers={'Authorization':'Bearer '+access}, params=params,
                             json=body, timeout=(5,25), allow_redirects=False)
        if not 200 <= r.status_code < 300:
            try:
                reason = r.json()['error']['errors'][0]['reason']
            except (ValueError,KeyError,IndexError,TypeError):
                reason = ''
            msg = {
                'quotaExceeded':'Исчерпана квота YouTube Data API. Повторите позже.',
                'accessNotConfigured':'Включите YouTube Data API v3 в проекте Music Shelf.',
                'youtubeSignupRequired':'Выберите Google-аккаунт с каналом YouTube.',
                'manualSortRequired':'В YouTube выберите ручную сортировку плейлиста.',
                'playlistNotFound':'Плейлист не найден или закрыт.',
                'playlistItemsNotAccessible':'Нет доступа к трекам этого плейлиста.',
                'insufficientPermissions':'Переподключите Google и разрешите управление YouTube.'
            }.get(reason, 'Подключите Google заново.' if r.status_code==401 else 'Проверьте доступ к YouTube и разрешения приложения.')
            raise LibraryError(f'YouTube Data API ({r.status_code}). {msg}')
        return {} if r.status_code==204 else r.json()

    def pages(self, resource, **params):
        while True:
            result = self.call(resource,maxResults=50,**params)
            yield from result.get('items',[])
            if not result.get('nextPageToken'):
                break
            params['pageToken']=result['nextPageToken']

    def get_library_playlists(self,limit=None):
        return [dict(playlistId=p['id'],title=p['snippet']['title'],owned=True,
                     thumbnails=images(p['snippet'])) for p in
                self.pages('playlists',part='snippet',mine='true')]

    def get_playlist(self,p,limit=None):
        info = self.call('playlists',part='snippet',id=p).get('items',[])
        if not info:
            raise LibraryError('Плейлист не найден. Обновите библиотеку.')
        sn = info[0]['snippet']
        tracks=[]
        for item in self.pages('playlistItems',part='snippet,status',playlistId=p):
            s=item['snippet']
            tracks.append(dict(videoId=s['resourceId'].get('videoId'),setVideoId=item['id'],
                               title=s['title'],thumbnails=images(s),
                               artists=[dict(name=s.get('videoOwnerChannelTitle',''))],
                               isAvailable=s['title'] not in ('Deleted video','Private video')))
        return dict(title=sn['title'],owned=True,tracks=tracks,thumbnails=images(sn))

    def create_playlist(self,title,description,privacy_status):
        return self.call('playlists','POST',dict(snippet=dict(title=title,description=description),
                         status=dict(privacyStatus='private')),part='snippet,status')['id']

    def add_playlist_items(self,p,ids):
        self.call('playlistItems','POST',dict(snippet=dict(playlistId=p,
                  resourceId=dict(kind='youtube#video',videoId=ids[0]))),part='snippet')
        return dict(status=OK)

    def remove_playlist_items(self,p,items):
        key=items[0]['setVideoId']
        records=self.call('playlistItems',part='snippet',id=key).get('items',[])
        if not records or records[0]['snippet']['playlistId']!=p or records[0]['snippet']['resourceId']['videoId']!=items[0]['videoId']:
            raise LibraryError('Исходный список изменился. Обновите страницу.')
        self.call('playlistItems','DELETE',id=key)
        return OK

    def edit_playlist(self,p,title=None,moveItem=None):
        if title is not None:
            sn=self.call('playlists',part='snippet',id=p)['items'][0]['snippet']
            body={k:sn[k] for k in ('description','tags','defaultLanguage') if k in sn}
            self.call('playlists','PUT',dict(id=p,snippet=dict(body,title=title)),part='snippet')
        else:
            key,before=moveItem if isinstance(moveItem,tuple) else (moveItem,None)
            items=self.get_playlist(p)['tracks']
            source=next(t for t in items if t['setVideoId']==key)
            remaining=[t['setVideoId'] for t in items if t['setVideoId']!=key]
            position=remaining.index(before) if before else len(remaining)
            self.call('playlistItems','PUT',dict(id=key,snippet=dict(playlistId=p,position=position,
                      resourceId=dict(kind='youtube#video',videoId=source['videoId']))),part='snippet')
        return OK
