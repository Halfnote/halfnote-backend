from rest_framework import serializers
from .models import HEADLINE_MAX, BODY_MAX, Album, Review, Genre, ReviewLike, Activity, Comment, List, ListItem, ListLike, Artist, Song

class GenreSerializer(serializers.ModelSerializer):
    class Meta:
        model = Genre
        fields = ['id', 'name']


class SongSerializer(serializers.ModelSerializer):
    class Meta:
        model = Song
        fields = ['id', 'position', 'title', 'duration_seconds']


class ArtistSerializer(serializers.ModelSerializer):
    """Serializer for Artist model with all Discogs fields"""
    discogs_url = serializers.SerializerMethodField()

    def get_discogs_url(self, artist):
        return f'https://www.discogs.com/artist/{artist.discogs_id}'

    class Meta:
        model = Artist
        fields = [
            'id', 'discogs_id', 'name', 'real_name', 'profile',
            'primary_image_url', 'images', 'name_variations', 'urls',
            'members', 'discogs_url', 'data_quality',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

class CommentSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    user_avatar = serializers.SerializerMethodField()
    user_avatar_preset = serializers.CharField(source='user.avatar_preset', read_only=True)

    class Meta:
        model = Comment
        fields = ['id', 'username', 'user_avatar', 'user_avatar_preset', 'content', 'created_at']
        read_only_fields = ['id', 'username', 'user_avatar', 'created_at']

    def get_user_avatar(self, obj):
        try:
            if obj.user.avatar:
                return obj.user.avatar.url
            return None
        except Exception:
            return None


class ReviewSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    user_avatar = serializers.SerializerMethodField()
    user_avatar_preset = serializers.CharField(source='user.avatar_preset', read_only=True)
    user_is_staff = serializers.BooleanField(source='user.is_staff', read_only=True)
    user_genres = GenreSerializer(many=True, read_only=True)
    album_title = serializers.CharField(source='album.title', read_only=True)
    album_artist = serializers.CharField(source='album.artist', read_only=True)
    album_cover = serializers.CharField(source='album.cover_url', read_only=True)
    album_artist_photo = serializers.CharField(source='album.artist_photo_url', read_only=True)
    album_year = serializers.IntegerField(source='album.year', read_only=True)
    album_discogs_id = serializers.CharField(source='album.discogs_id', read_only=True)
    likes_count = serializers.SerializerMethodField()
    is_liked_by_user = serializers.SerializerMethodField()
    comments_count = serializers.SerializerMethodField()
    favorite_song = SongSerializer(read_only=True)
    
    class Meta:
        model = Review
        fields = ['id', 'username', 'user_avatar', 'user_avatar_preset', 'user_is_staff', 'rating', 'headline', 'body', 'content', 'user_genres', 'created_at', 
                  'album_title', 'album_artist', 'album_cover', 'album_artist_photo', 'album_year', 'album_discogs_id', 'is_pinned',
                  'likes_count', 'is_liked_by_user', 'comments_count', 'favorite_song']
        read_only_fields = ['id', 'created_at']
    
    def get_user_avatar(self, obj):
        try:
            if obj.user.avatar:
                return obj.user.avatar.url
            return None
        except Exception:
            return None

    def get_likes_count(self, obj):
        try:
            # Use prefetched data to avoid N+1 queries
            return len(obj.likes.all())
        except Exception:
            return 0

    def get_is_liked_by_user(self, obj):
        try:
            request = self.context.get('request')
            if request and request.user.is_authenticated:
                # Use prefetched data instead of filtering
                return any(like.user_id == request.user.id for like in obj.likes.all())
            return False
        except Exception:
            return False

    def get_comments_count(self, obj):
        try:
            # Use prefetched data to avoid N+1 queries
            return len(obj.comments.all())
        except Exception:
            return 0

PICK_A_SONG = 'Pick a song from this album'


class ReviewWriteSerializer(serializers.ModelSerializer):
    """Input for creating and editing a review. Pass partial=True for edits, or context['album'] for creates."""
    rating = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=10)
    headline = serializers.CharField(required=False, allow_blank=True, max_length=HEADLINE_MAX)
    body = serializers.CharField(required=False, allow_blank=True, max_length=BODY_MAX)
    favorite_song_id = serializers.PrimaryKeyRelatedField(
        source='favorite_song', queryset=Song.objects.all(), required=False, allow_null=True,
        error_messages={'does_not_exist': PICK_A_SONG, 'incorrect_type': PICK_A_SONG})

    class Meta:
        model = Review
        fields = ['rating', 'headline', 'body', 'favorite_song_id']
        # The model's check constraints are enforced in validate() with friendlier messages.
        validators = []

    def validate_headline(self, value):
        if '\n' in value or '\r' in value:
            raise serializers.ValidationError('No line breaks')
        return value

    def validate_favorite_song_id(self, song):
        album = self.instance.album if self.instance else self.context['album']
        if song and song.album_id != album.pk:
            raise serializers.ValidationError(PICK_A_SONG)
        return song

    def validate(self, attrs):
        # On a partial edit, judge the review as it will stand after the change.
        def final(field):
            if field in attrs:
                return attrs[field]
            return getattr(self.instance, field) if self.instance else Review._meta.get_field(field).get_default()

        if final('rating') is None and not final('headline'):
            raise serializers.ValidationError('Add a rating or a headline')
        if final('body') and not final('headline'):
            raise serializers.ValidationError({'body': 'Add a headline before the body'})
        return attrs


class AlbumSerializer(serializers.ModelSerializer):
    genres = GenreSerializer(many=True, read_only=True)
    artist_rel = ArtistSerializer(read_only=True)
    discogs_url = serializers.SerializerMethodField()

    def get_discogs_url(self, album):
        return f'https://www.discogs.com/master/{album.discogs_id}'

    class Meta:
        model = Album
        fields = [
            'id', 'title', 'artist', 'artist_rel', 'year', 'cover_url', 'artist_photo_url',
            'discogs_id', 'label', 'genres', 'discogs_genres', 'discogs_styles',
            'tracklist', 'credits', 'discogs_url', 'created_at', 'updated_at'
        ]

class AlbumSearchResultSerializer(serializers.Serializer):
    title = serializers.CharField()
    artist = serializers.CharField(required=False)
    year = serializers.IntegerField(required=False)
    cover_image = serializers.URLField(required=False)
    artist_photo_url = serializers.URLField(required=False)
    discogs_id = serializers.CharField(source='id')
    genres = serializers.ListField(child=serializers.CharField(), required=False, source='genre')
    styles = serializers.ListField(child=serializers.CharField(), required=False, source='style')


class ActivitySerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    target_user = serializers.SerializerMethodField()
    
    # Review details if activity is review-related
    review_details = serializers.SerializerMethodField()
    comment_details = serializers.SerializerMethodField()
    
    class Meta:
        model = Activity
        fields = ['id', 'user', 'activity_type', 'target_user', 
                  'review_details', 'comment_details', 'created_at']
    
    def get_user(self, obj):
        try:
            return {
                'username': obj.user.username,
                'avatar': obj.user.avatar.url if obj.user.avatar else None,
                'avatar_preset': obj.user.avatar_preset,
                'is_staff': obj.user.is_staff
            }
        except Exception:
            return {
                'username': 'Unknown',
                'avatar': None,
                'avatar_preset': None,
                'is_staff': False
            }

    def get_target_user(self, obj):
        try:
            if obj.target_user:
                return {
                    'username': obj.target_user.username,
                    'avatar': obj.target_user.avatar.url if obj.target_user.avatar else None,
                    'avatar_preset': obj.target_user.avatar_preset,
                    'is_staff': obj.target_user.is_staff
                }
            return None
        except Exception:
            return None
    
    def get_review_details(self, obj):
        try:
            if obj.review:
                request = self.context.get('request')
                is_liked_by_user = False
                if request and request.user.is_authenticated:
                    # Use prefetched data to avoid extra query
                    is_liked_by_user = any(like.user_id == request.user.id for like in obj.review.likes.all())

                review_data = {
                    'id': obj.review.id,
                    'rating': obj.review.rating,
                    'headline': obj.review.headline,
                    'body': obj.review.body,
                    # ponytail: deprecated cut preview; remove once web ActivityReviewCard reads headline.
                    'content': obj.review.content[:100] + '...' if len(obj.review.content) > 100 else obj.review.content,
                    'is_liked_by_user': is_liked_by_user,
                    'user_genres': [{'id': g.id, 'name': g.name} for g in obj.review.user_genres.all()],
                    'album': {
                        'title': obj.review.album.title,
                        'artist': obj.review.album.artist,
                        'year': obj.review.album.year,
                        'cover_url': obj.review.album.cover_url,
                        'discogs_id': obj.review.album.discogs_id,
                    },
                    'user': {
                        'username': obj.review.user.username,
                        'avatar': obj.review.user.avatar.url if obj.review.user.avatar else None,
                        'avatar_preset': obj.review.user.avatar_preset,
                        'is_staff': obj.review.user.is_staff
                    }
                }

                # Use prefetched data for counts - much faster than .count() queries
                review_data['likes_count'] = len(obj.review.likes.all())
                review_data['comments_count'] = len(obj.review.comments.all())

                return review_data
            return None
        except Exception:
            return None
    
    def get_comment_details(self, obj):
        try:
            if obj.comment:
                return {
                    'id': obj.comment.id,
                    'content': obj.comment.content,
                    'created_at': obj.comment.created_at,
                }
            return None
        except Exception:
            return None


class ListItemSerializer(serializers.ModelSerializer):
    album = serializers.SerializerMethodField()
    album_id = serializers.UUIDField(write_only=True)
    
    class Meta:
        model = ListItem
        fields = ['id', 'album', 'album_id', 'order', 'added_at']
        read_only_fields = ['id', 'added_at']
    
    def get_album(self, obj):
        try:
            album_data = AlbumSerializer(obj.album).data

            # Add user review information if available
            request = self.context.get('request')
            if request and request.user.is_authenticated:
                user_review = Review.latest(request.user, obj.album)
                if user_review:
                    album_data['user_review_id'] = user_review.id
                    album_data['user_rating'] = user_review.rating

            return album_data
        except Exception:
            # Return minimal album data if there's an error
            return {
                'id': str(obj.album.id) if obj.album else None,
                'title': 'Unknown Album',
                'artist': 'Unknown Artist'
            }


class ListSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    items = ListItemSerializer(many=True, read_only=True)
    album_count = serializers.SerializerMethodField()
    likes_count = serializers.SerializerMethodField()
    is_liked_by_user = serializers.SerializerMethodField()
    
    class Meta:
        model = List
        fields = ['id', 'name', 'description', 'is_public', 'created_at', 'updated_at',
                  'user', 'items', 'album_count', 'likes_count', 'is_liked_by_user']
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_user(self, obj):
        try:
            return {
                'username': obj.user.username,
                'avatar': obj.user.avatar.url if obj.user.avatar else None,
                'avatar_preset': obj.user.avatar_preset,
                'is_staff': obj.user.is_staff
            }
        except Exception:
            return {
                'username': 'Unknown',
                'avatar': None,
                'avatar_preset': None,
                'is_staff': False
            }

    def get_album_count(self, obj):
        try:
            return obj.items.count()
        except Exception:
            return 0

    def get_likes_count(self, obj):
        try:
            return obj.likes.count()
        except Exception:
            return 0

    def get_is_liked_by_user(self, obj):
        try:
            request = self.context.get('request')
            if request and request.user.is_authenticated:
                return obj.likes.filter(user=request.user).exists()
            return False
        except Exception:
            return False


class ListSummarySerializer(serializers.ModelSerializer):
    """Simplified serializer for list previews"""
    user = serializers.SerializerMethodField()
    album_count = serializers.SerializerMethodField()
    likes_count = serializers.SerializerMethodField()
    first_albums = serializers.SerializerMethodField()
    
    class Meta:
        model = List
        fields = ['id', 'name', 'description', 'created_at', 'updated_at',
                  'user', 'album_count', 'likes_count', 'first_albums']
    
    def get_user(self, obj):
        try:
            return {
                'username': obj.user.username,
                'avatar': obj.user.avatar.url if obj.user.avatar else None,
                'avatar_preset': obj.user.avatar_preset,
                'is_staff': obj.user.is_staff
            }
        except Exception:
            return {
                'username': 'Unknown',
                'avatar': None,
                'avatar_preset': None,
                'is_staff': False
            }

    def get_album_count(self, obj):
        try:
            return obj.items.count()
        except Exception:
            return 0

    def get_likes_count(self, obj):
        try:
            return obj.likes.count()
        except Exception:
            return 0

    def get_first_albums(self, obj):
        try:
            # Return first 4 album covers for preview
            first_items = obj.items.select_related('album')[:4]
            return [{
                'id': item.album.id,
                'title': item.album.title,
                'artist': item.album.artist,
                'cover_url': item.album.cover_url
            } for item in first_items]
        except Exception:
            return [] 