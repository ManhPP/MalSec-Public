// Guacamole 1.5.5 keeps authentication in localStorage by default. Keep only
// its in-memory copy; a new frame authenticates using the HttpOnly VM cookie.
angular.module('auth').config(['$provide', function ($provide) {
  $provide.decorator('localStorageService', ['$delegate', function (storage) {
    var auth = null
    var getItem = storage.getItem
    var setItem = storage.setItem
    var removeItem = storage.removeItem

    removeItem.call(storage, 'GUAC_AUTH')
    storage.getItem = function (key) {
      return key === 'GUAC_AUTH' ? auth : getItem.apply(storage, arguments)
    }
    storage.setItem = function (key, value) {
      if (key === 'GUAC_AUTH') auth = value
      else return setItem.apply(storage, arguments)
    }
    storage.removeItem = function (key) {
      if (key === 'GUAC_AUTH') auth = null
      else return removeItem.apply(storage, arguments)
    }
    return storage
  }])
}])
